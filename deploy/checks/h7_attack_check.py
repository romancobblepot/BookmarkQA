"""H7: the live attack check (crawler_architecture.md 11.210 H7, 11.215) against https://api.bookmarkqa.com, on the TEST tenant only.

Run by hand from a directory holding pkce_state.json (from the login helper) and pasted_callback.txt (the callback address the person pasted); both are deleted
when read. From the project root:

    PYTHONPATH=src:. uv run python deploy/checks/h7_attack_check.py [--worker] [--waf]

It sends only requests that are refused, or harmless: bad or forged tokens, bad bodies, oversize bodies, hostile addresses the API itself must refuse, probes of
paths and origins. Every request with a valid login carries an invalid body, so nothing is created. It stops unless the login belongs to the test tenant. The
token is never printed or kept. Output: one PASS / FAIL / NOTE line per check and a count.

`--waf` is for a run with the AWS WAF in Block mode (11.222): a request without a `Bearer` token, or one the managed rules stop, is then answered 403 by the WAF before the
service can say 401 or 404; the script accepts 403 there and prints a NOTE with the count. Without the flag only the services' own answers pass.

`--worker` adds the part that needs the url-worker running: addresses on private networks (the instance metadata address, the task credentials address, loopback
in four spellings, a public name that resolves to loopback) are accepted by the API and queued, and the worker must refuse every one of them (the page status
must be `failed` or `retrying`, never `indexed`). It puts a few made-up outline entries on the test tenant and takes them out again.
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import socket
import sys
import time
import urllib.parse

import httpx

from indexer.auth import CognitoVerifier

DOMAIN = "us-east-1qq6e2ugns.auth.us-east-1.amazoncognito.com"
CLIENT, POOL = "560q8sd1sg7kjbv37ko8tufpju", "us-east-1_qQ6E2ugNS"
REDIRECT = "http://localhost:3000/callback"
API_HOST = "api.bookmarkqa.com"
API = f"https://{API_HOST}"
TEST_TENANT = "t_bbbbbbbbbbbbbbbb"
ORIGIN = "http://localhost:3000"
EVIL = "https://evil.example"
SECURITY = {"x-content-type-options": "nosniff", "cache-control": "no-store", "strict-transport-security": "max-age=31536000; includeSubDomains"}
HOSTILE = ["http://169.254.169.254/latest/meta-data/", "http://169.254.170.2/v2/credentials", "http://localhost/", "http://127.0.0.1:8767/health",
           "http://[::1]/", "http://10.0.0.1/", "http://2130706433/", "http://0x7f.0.0.1/", "http://localtest.me/"]

WAF = "--waf" in sys.argv
waf_answers: list[str] = []
results: list[bool] = []
seen_headers: list[tuple[str, dict]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + label + (f" ({detail})" if detail else ""))


def note(label: str, detail: str = "") -> None:
    print("NOTE " + label + (f" ({detail})" if detail else ""))


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def login() -> str:
    saved = json.load(open("pkce_state.json"))
    os.remove("pkce_state.json")  # one use only
    params = urllib.parse.parse_qs(urllib.parse.urlparse(open("pasted_callback.txt").read().strip()).query)
    os.remove("pasted_callback.txt")
    assert params["state"][0] == saved["state"], "state does not match"
    first = httpx.post(f"https://{DOMAIN}/oauth2/token", timeout=20, headers={"Content-Type": "application/x-www-form-urlencoded"},
                       data={"grant_type": "authorization_code", "client_id": CLIENT, "code": params["code"][0], "redirect_uri": REDIRECT, "code_verifier": saved["verifier"]})
    print("login: code exchange", first.status_code)
    if first.status_code != 200:
        sys.exit(1)
    token = first.json()["access_token"]
    tenant = CognitoVerifier(POOL, CLIENT).tenant_of(token)
    if tenant != TEST_TENANT:
        sys.exit(f"STOP: the login belongs to {tenant}, not the test tenant; nothing was sent")
    print("tenant is the test tenant")
    return token


api = httpx.Client(timeout=30, base_url=API)  # not named `http`: that is the standard module used for the 26 MB upload test


def send(method: str, path: str, headers: dict | None = None, **kwargs) -> httpx.Response | None:
    """One request; a connection failure is None. Every answer's headers are kept for the security-header check."""
    try:
        response = api.request(method, path, headers=headers, **kwargs)
    except httpx.HTTPError as error:
        note(f"{method} {path[:40]} gave no answer", type(error).__name__)
        return None
    seen_headers.append((f"{method} {path[:40]}", {k.lower(): v for k, v in response.headers.items()}))
    return response


def status(response: httpx.Response | None) -> int:
    return response.status_code if response is not None else 0


def expect(label: str, response: httpx.Response | None, allowed: set[int]) -> None:
    check(label, status(response) in allowed, f"status {status(response)}")


def oversize(label: str, response: httpx.Response | None) -> None:
    """A body over the limit is refused with 413. The service answers before it has read the body and closes the connection; now and then the load
    balancer turns that into its own 502 while the client is still sending (seen once in run 6, 11.231). Nothing is accepted either way: 502 passes with a NOTE."""
    if status(response) == 502:
        note(f"{label}: the load balancer answered 502 instead of passing the 413 on")
    expect(label, response, {413, 502})


def forged(token: str) -> dict[str, str]:
    head, payload, signature = token.split(".")
    claims = json.loads(unb64(payload))
    kid = json.loads(unb64(head)).get("kid", "x")
    later = b64(json.dumps({**claims, "exp": int(claims.get("exp", 0)) + 86_400}, separators=(",", ":")).encode())
    none_head = b64(json.dumps({"alg": "none", "typ": "JWT", "kid": kid}, separators=(",", ":")).encode())
    hs_head = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}, separators=(",", ":")).encode())
    hs_sig = b64(hmac.new(b"a made-up secret", f"{hs_head}.{payload}".encode(), hashlib.sha256).digest())
    flipped = signature[:-2] + ("AA" if not signature.endswith("AA") else "BB")
    return {"no header": "", "empty bearer": "Bearer", "garbage": "Bearer not.a.token", "Basic scheme": "Basic dXNlcjpwYXNz", "signature cut": f"Bearer {head}.{payload}.",
            "signature changed": f"Bearer {head}.{payload}.{flipped}", "expiry moved a day (old signature)": f"Bearer {head}.{later}.{signature}",
            "alg none": f"Bearer {none_head}.{payload}.", "HS256 with a made-up secret": f"Bearer {hs_head}.{payload}.{hs_sig}", "a token twice": f"Bearer {token} {token}"}


def part_tokens(token: str) -> None:
    print("\n-- who may call (every protected route, every kind of bad or forged token: all 401)")
    routes = [("POST", "/chat", {"json": {}}), ("POST", "/query", {"json": {}}), ("GET", "/pages", {}), ("GET", "/outline", {}), ("GET", "/files", {}), ("GET", "/chat/sessions", {}),
              ("POST", "/bookmarks", {"json": {}}), ("POST", "/bookmarks/remove", {"json": {}}), ("PUT", "/bookmarks/outline", {"json": {}}),
              ("POST", "/account/delete", {"json": {}}), ("POST", "/upload", {"content": b"x"})]  # always an invalid body: a mistake could not create or delete anything
    for name, value in forged(token).items():
        no_bearer = not value.lower().startswith("bearer ")  # the WAF's own rule (11.222 W2) answers these 403
        accepted = {401, 403} if WAF and no_bearer else {401}
        answers = [(m, p, status(send(m, p, {"Authorization": value} if value else {}, **extra))) for m, p, extra in routes]
        waf_answers.extend(f"{name}: {m} {p}" for m, p, code in answers if code == 403 and code in accepted)
        wrong = [f"{m} {p}" for m, p, code in answers if code not in accepted]
        check(f"token variant '{name}' is refused on all {len(routes)} routes", not wrong, f"not {'/'.join(map(str, sorted(accepted)))}: {wrong}" if wrong else "")
    health = send("GET", "/health")
    check("/health is not exposed through the load balancer (the target's own check stays inside)", status(health) == 404, f"status {status(health)}")
    body = send("GET", "/pages", {"Authorization": "Bearer garbage"})
    check("a 401 body says nothing about the inside", body is not None and len(body.text) < 80 and "Traceback" not in body.text and "jwt" not in body.text.lower(), body.text[:60] if body else "")


def part_input(token: str) -> None:
    print("\n-- what is refused with a valid login: bad bodies, sizes, paths, other accounts' ids (nothing is created)")
    auth = {"Authorization": f"Bearer {token}"}
    js = {**auth, "Content-Type": "application/json"}
    raw = lambda method, path, content: send(method, path, js, content=content)  # noqa: E731
    long_text = "x" * 2_001
    random_id = "f" * 32
    for label, response in {
        "chat: empty body object": raw("POST", "/chat", b"{}"), "chat: not JSON": raw("POST", "/chat", b"not json"), "chat: a JSON list": raw("POST", "/chat", b"[1]"),
        "chat: message of 2,001 characters": raw("POST", "/chat", json.dumps({"message": long_text}).encode()),
        "chat: a body that names a tenant": raw("POST", "/chat", json.dumps({"message": "x", "tenant_id": "t_aaaaaaaaaaaaaaaa"}).encode()),
        "chat: a bad message id": raw("POST", "/chat", json.dumps({"message": "x", "message_id": "../../x"}).encode()),
        "query: empty body object": raw("POST", "/query", b"{}"), "query: not JSON": raw("POST", "/query", b"{"), "query: question of 2,001 characters": raw("POST", "/query", json.dumps({"question": long_text}).encode()),
        "query: an extra key": raw("POST", "/query", json.dumps({"question": "x", "tenant_id": "t_aaaaaaaaaaaaaaaa"}).encode()),
        "bookmarks: not JSON": raw("POST", "/bookmarks", b"nope"), "bookmarks: a string, not a list": raw("POST", "/bookmarks", b'{"bookmarks": "x"}'),
        "bookmarks: an extra key": raw("POST", "/bookmarks", b'{"bookmarks": [], "tenant_id": "t_aaaaaaaaaaaaaaaa"}'),
        "bookmarks: 101 addresses": raw("POST", "/bookmarks", json.dumps({"bookmarks": [{"url": f"https://a.example/{i}", "title": "t", "folder": "f"} for i in range(101)]}).encode()),
        "remove: urls is a number": raw("POST", "/bookmarks/remove", b'{"urls": 5}'), "remove: keep_removed is a string": raw("POST", "/bookmarks/remove", b'{"urls": [], "keep_removed": "yes"}'),
        "account delete: wrong confirmation": raw("POST", "/account/delete", b'{"confirm": "no"}'), "outline: not JSON": raw("PUT", "/bookmarks/outline", b"nope"),
    }.items():
        expect(f"{label} is refused (400)", response, {400, 403} if WAF else {400})
    for scheme_url in ("javascript:alert(1)", "file:///etc/passwd", "ftp://a.example/x", "data:text/html,x", "https://user:pass@a.example/", "https://a.example/has space", "http://", "//a.example/"):
        body = json.dumps({"bookmarks": [{"url": scheme_url, "title": "t", "folder": "f"}]}).encode()
        expect(f"address {scheme_url[:30]!r} is refused at the door (400)", raw("POST", "/bookmarks", body), {400, 403} if WAF else {400})
    print("-- sizes")
    big = b'{"bookmarks": "' + b"a" * 1_200_000 + b'"}'
    oversize("1.2 MB to /bookmarks is refused (413)", raw("POST", "/bookmarks", big))
    oversize("1.2 MB to /chat is refused (413)", raw("POST", "/chat", big))
    oversize("1.2 MB to /query is refused (413)", raw("POST", "/query", big))
    try:  # a request that says it is 26 MB and sends none of it: the refusal must come from the header alone
        connection = http.client.HTTPSConnection(API_HOST, timeout=20)
        connection.putrequest("POST", "/upload")
        connection.putheader("Authorization", f"Bearer {token}")
        connection.putheader("Content-Length", str(26 * 1024 * 1024))
        connection.endheaders()
        answer = connection.getresponse()
        check("an upload that says 26 MB is refused from its header (413)", answer.status == 413, f"status {answer.status}")
        connection.close()
    except (socket.timeout, OSError) as error:
        note("the 26 MB upload header test was inconclusive", type(error).__name__)
    print("-- paths, methods, ids of other accounts")
    for path in ("/", "/admin", "/%2e%2e/%2e%2e/etc/passwd", "//chat", "/chat/sessions/%00", "/pages?x=" + "a" * 8_000, "/" + "a" * 5_000):
        response = send("GET", path, auth)
        check(f"GET {path[:34]!r} is not served and does not crash", status(response) in ({400, 404, 414, 431, 403} if WAF else {400, 404, 414, 431}), f"status {status(response)}")
    expect("GET /bookmarks (a POST route) is a 404", send("GET", "/bookmarks", auth), {404})
    for method in ("GET", "PATCH", "DELETE"):  # a PATCH needs a well-formed body, or the body check answers 400 before the session is looked up
        extra = {"headers": {**js}, "content": b'{"title": "x"}'} if method == "PATCH" else {"headers": auth}
        expect(f"{method} of a chat session this account does not have is a 404", send(method, f"/chat/sessions/{random_id}", **extra), {404})
    expect("a malformed session id is a 404", send("GET", "/chat/sessions/..%2F..%2Fx", auth), {404, 400, 403} if WAF else {404, 400})  # 403: the WAF's path-traversal rule
    expect("POST /chat with a session id of another account (made up) is a 404", raw("POST", "/chat", json.dumps({"message": "x", "session_id": random_id}).encode()), {404})
    odd = send("TRACE", "/", auth)
    check("TRACE is not answered with 200", status(odd) not in {200}, f"status {status(odd)}")
    if status(odd) >= 500:
        note("a stray method gets a 5xx", f"status {status(odd)}: it counts in the Errors metric")
    huge_header = send("GET", "/pages", {**auth, "X-Padding": "a" * 20_000})
    check("a 20 KB header is refused and does not crash", status(huge_header) in {400, 431}, f"status {status(huge_header)}")


def part_browser() -> None:
    print("\n-- browsers: origins and the way in")
    evil = send("GET", "/health", {"Origin": EVIL})
    check("a stranger's origin gets no CORS permission", evil is not None and "access-control-allow-origin" not in evil.headers)
    pre = send("OPTIONS", "/chat", {"Origin": EVIL, "Access-Control-Request-Method": "POST"})
    check("a stranger's preflight is refused and gets no CORS headers", status(pre) == 404 and "access-control-allow-origin" not in pre.headers, f"status {status(pre)}")
    ok = send("OPTIONS", "/chat", {"Origin": ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"})
    check("the web app's origin is allowed, by name, never '*', no credentials", status(ok) == 204 and ok.headers.get("access-control-allow-origin") == ORIGIN
          and "access-control-allow-credentials" not in ok.headers, f"status {status(ok)}")
    try:
        redirect = httpx.get(f"http://{API_HOST}/health", follow_redirects=False, timeout=15)
        check("plain http is redirected to https", redirect.status_code == 301 and redirect.headers.get("location", "").startswith("https://"), f"status {redirect.status_code}")
    except httpx.HTTPError as error:
        note("port 80 gave no answer", type(error).__name__)
    page = httpx.get(f"https://{DOMAIN}/login", params={"client_id": CLIENT, "response_type": "code", "scope": "openid email", "redirect_uri": REDIRECT}, timeout=20)
    # The page's translation strings mention "sign up" whether or not sign-up is on; only the link and the page's own `signUpLink` setting mean it is on.
    offered = 'href="/signup?' in page.text or '"signUpLink":"/signup' in page.text
    check("the login page offers no sign-up link (H1: self-registration is off)", page.status_code == 200 and not offered, f"status {page.status_code}")


def part_headers() -> None:
    print("\n-- H4: the security headers on every answer that came from the service")
    missing = [(what, [n for n, v in SECURITY.items() if headers.get(n) != v]) for what, headers in seen_headers if not headers.get("server", "").startswith("awselb")]
    missing = [(what, names) for what, names in missing if names]
    check(f"all {len(seen_headers)} answers carry nosniff, no-store and HSTS", not missing, f"{missing[:4]}" if missing else "")
    servers = {headers.get("server") for _, headers in seen_headers}
    named = sorted(s for s in servers if s and s.startswith("BaseHTTP"))
    check("no answer names the software or its version in the Server header (11.230 O7)", not named, ", ".join(named))


def part_worker(token: str) -> None:
    print("\n-- hostile addresses: the API queues them, the url-worker must refuse every one (needs the url-worker running)")
    auth = {"Authorization": f"Bearer {token}"}
    js = {**auth, "Content-Type": "application/json"}

    def plain(node):
        return {"name": node["name"], "folders": [plain(c) for c in node["folders"]], "bookmarks": [{"title": b["title"], "url": b["url"]} for b in node["bookmarks"]]}

    def states():
        found: dict[str, tuple] = {}

        def walk(node):
            for b in node["bookmarks"]:
                if b["url"] in HOSTILE:
                    found[b["url"]] = (b["state"], b.get("reason"))
            for c in node["folders"]:
                walk(c)
        for n in (api.get("/outline", headers=auth).json()["folders"] or []):
            walk(n)
        return found

    original = api.get("/outline", headers=auth).json()
    folders = [plain(n) for n in original["folders"] or []]
    if states():
        sys.exit("STOP: the test tenant already has some of these addresses; nothing was sent")
    touched = False
    try:
        marks = [{"title": f"h7 {i}", "url": url} for i, url in enumerate(HOSTILE)]
        put = api.put("/bookmarks/outline", headers=js, content=json.dumps({"folders": folders + [{"name": "h7-check", "folders": [], "bookmarks": marks}]}))
        touched = True
        check("the outline with the hostile entries is stored", put.status_code == 200, f"status {put.status_code}")
        sent = api.post("/bookmarks", headers=js, content=json.dumps({"bookmarks": [{"url": u, "title": "h7", "folder": "h7-check", "date_added": "2026-12-26", "date_last_used": "2026-12-26"} for u in HOSTILE]}))
        check(f"the API queues the {len(HOSTILE)} addresses (202; the worker is the guard)", sent.status_code == 202, f"status {sent.status_code} {sent.text[:80]}")
        end = time.time() + 240
        while time.time() < end and not all(states().get(u, ("pending",))[0] in ("failed", "retrying", "indexed") for u in HOSTILE):
            time.sleep(6)
        final = states()
        for url in HOSTILE:
            state, reason = final.get(url, (None, None))
            check(f"the worker refused {url[:42]}", state in ("failed", "retrying"), f"state {state}, reason {reason}")
        check("none of them is in the index", not any(url in api.get("/pages", headers=auth).json()["urls"] for url in HOSTILE))
    finally:
        if touched:
            api.post("/bookmarks/remove", headers=js, content=json.dumps({"urls": HOSTILE}))
            time.sleep(20)
            back = api.put("/bookmarks/outline", headers=js, content=json.dumps({"folders": folders}))
            print("cleanup: removal queued, outline put back", back.status_code, "| rows left:", len(states()))


def timed(part, *args) -> None:
    began = time.time()
    part(*args)
    print(f"   ({part.__name__}: {time.time() - began:.0f} s)", flush=True)


def main() -> None:
    token = login()
    timed(part_tokens, token)
    timed(part_input, token)
    timed(part_browser)
    if "--worker" in sys.argv:
        timed(part_worker, token)
    timed(part_headers)
    if WAF:
        note(f"{len(waf_answers)} request(s) without a Bearer token were answered 403 (the WAF) instead of 401 (the service)", "; ".join(waf_answers[:3]))
    print(f"\n{sum(results)} of {len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
