"""Security headers on every reply of the two services (crawler_architecture.md 11.210 H4, 11.213).

A mixin for the request handlers of `indexer.service` and `indexer.ingest_service`: whatever a handler sends (a JSON reply, a 204 preflight, a stream, a 404, the
health check), these headers are added once when the headers end, unless the handler already set that header itself:

    X-Content-Type-Options: nosniff     a browser must not guess a reply's type (everything here is JSON or text/event-stream)
    Cache-Control: no-store             no browser, proxy or cache keeps an answer: it holds one person's bookmarks, chats or files
    Strict-Transport-Security: ...      a browser that saw this over HTTPS uses HTTPS for this host for a year (browsers ignore it over plain HTTP, so the
                                        local runs and the load balancer's plain-HTTP hop are not affected)

The `Server` header says only `server` (`version_string`), not the software and its version.
The chat stream used to say `Cache-Control: no-cache`; it now says `no-store` like every other reply (it is the same header, so there is one, not two).
"""

HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


class SecureHeaders:
    """Put first in a handler's bases: `class Handler(SecureHeaders, BaseHTTPRequestHandler)`."""

    def version_string(self):
        """The `Server` header: no software name or version (`BaseHTTP/0.6 Python/3.12.x` told a stranger what runs here, 11.230 O7)."""
        return "server"

    def send_response(self, code, message=None):
        self._header_names = set()
        super().send_response(code, message)

    def send_header(self, keyword, value):
        self._header_names.add(keyword.lower())
        super().send_header(keyword, value)

    def end_headers(self):
        for name, value in HEADERS.items():
            if name.lower() not in self._header_names:
                super().send_header(name, value)
        super().end_headers()
