"""Browser access (CORS), shared by the query service and the ingestion API (crawler_architecture.md 11.147).

A web page on another origin may call the API only from an origin listed in `INDEXER_CORS_ORIGINS` (comma separated; exact matches; `https://host[:port]`,
or `http://localhost[:port]` for development; no path). Not set = no CORS headers at all, the behaviour before this module. Never `*`, and an origin is
never reflected unless it is in the list. For a listed origin every reply carries `Access-Control-Allow-Origin` (that origin) and `Vary: Origin`, errors too,
so the page can read a 401 or a 409; a preflight `OPTIONS` (which carries no token) is answered 204. No cookies are used, so `Allow-Credentials` is never
sent: the token travels in the `Authorization` header. A browser extension needs none of this (its host permission bypasses CORS).
"""

import os
import re

ORIGIN = re.compile(r"(https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?|http://localhost(:[0-9]{1,5})?)")
ALLOW_METHODS = "GET, POST, PATCH, DELETE"
ALLOW_HEADERS = "Authorization, Content-Type, X-File-Name"  # X-File-Name: the name of an uploaded file (indexer.files, 11.200)
EXPOSE_HEADERS = "X-Request-Id, X-Cache, Retry-After"  # Retry-After: the wait of a 429 (11.211) and of a 409 "still answering"
MAX_AGE = "600"


def parse(text: str) -> tuple[str, ...]:
    """The origins in a comma separated list. Raises ValueError for an entry that is not an origin (a path, a wildcard, plain http, a typo): a service
    must not start with a list it would misread."""
    origins = []
    for entry in (part.strip().lower() for part in text.split(",")):
        if not entry:
            continue
        if not ORIGIN.fullmatch(entry):
            raise ValueError(f"INDEXER_CORS_ORIGINS: {entry!r} is not an origin (https://host[:port], or http://localhost[:port]; no path, no *)")
        origins.append(entry)
    return tuple(dict.fromkeys(origins))


def configured() -> tuple[str, ...]:
    return parse(os.environ.get("INDEXER_CORS_ORIGINS", ""))


def reply_headers(origin: str | None, allowed: tuple[str, ...]) -> dict[str, str]:
    """The headers every reply to a request from `origin` carries; none if the origin is absent or not listed."""
    if not origin or origin not in allowed:
        return {}
    return {"Access-Control-Allow-Origin": origin, "Vary": "Origin", "Access-Control-Expose-Headers": EXPOSE_HEADERS}


def preflight_headers(origin: str | None, allowed: tuple[str, ...]) -> dict[str, str] | None:
    """The headers of the 204 answer to a preflight, or None (answer 404) when the origin is absent or not listed."""
    base = reply_headers(origin, allowed)
    if not base:
        return None
    return {**base, "Access-Control-Allow-Methods": ALLOW_METHODS, "Access-Control-Allow-Headers": ALLOW_HEADERS, "Access-Control-Max-Age": MAX_AGE}
