"""The guard for the headless browser's network (crawler_architecture.md 11.196 H1).

Chromium is started with `--proxy-server=http://127.0.0.1:<port>` and `--proxy-bypass-list=<-loopback>`, so every request it makes (the page, its
redirects, scripts, images, frames, WebSockets) comes here, and nothing reaches the network any other way. Like `netguard.GuardedTransport` for the
httpx rungs, for every connection this proxy:
  - allows only ports 80 and 443 (an HTTPS page arrives as `CONNECT host:443`, a plain http one as `GET http://host/...`);
  - resolves the host itself, refuses it unless EVERY address the name has is public (netguard.resolve_public: private, loopback, link-local such as
    169.254.170.2 where the task's credentials are served, the VPC, IPv6 unique-local and the embedded-IPv4 forms), and then connects to the address
    it checked, so the name cannot point somewhere else between the check and the connection;
  - tunnels HTTPS as bytes: TLS runs end to end between Chromium and the site, so Chromium still checks the certificate.
A refused request gets `403` and the text "the address is not on the public internet"; the address is never in a message or a log. Anything else (another
way of asking, a path with no host, a head larger than 16 KB) is refused too.

Limits against a hostile page: 64 connections at a time, 40 MB through one connection, 120 MB for one page (`reset()` starts a new count), 30 s of silence
closes a connection, and the head of a request must arrive within 15 s.

Not for use outside the worker's browser rung (indexer.pagefetch); run nothing here directly.
"""

import asyncio
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

from indexer.netguard import ALLOWED_PORTS, AddressRefused, resolve_public

HEAD_LIMIT = 16 * 1024
HEAD_SECONDS = 15
CONNECT_SECONDS = 15
IDLE_SECONDS = 30
MAX_CONNECTIONS = 64
CONNECTION_BYTES = 40 * 1024 * 1024
PAGE_BYTES = 120 * 1024 * 1024
HOP_BY_HOP = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te", "trailer", "upgrade"}
REFUSAL = (b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nContent-Length: 42\r\nConnection: close\r\n\r\n"
           b"the address is not on the public internet\n")
BAD = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
UNREACHABLE = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


class GuardedProxy:
    def __init__(self, resolver: Callable = socket.getaddrinfo, connector: Callable | None = None, *, idle_s: float = IDLE_SECONDS,
                 connection_bytes: int = CONNECTION_BYTES, page_bytes: int = PAGE_BYTES, max_connections: int = MAX_CONNECTIONS) -> None:
        self.resolver, self.connector = resolver, connector or asyncio.open_connection
        self.idle_s, self.connection_bytes, self.page_bytes, self.max_connections = idle_s, connection_bytes, page_bytes, max_connections
        self.server: asyncio.Server | None = None
        self.port = 0
        self.used = 0  # bytes through the proxy since the page began
        self.open = 0  # connections being served
        self.refused = 0  # requests refused since the start (a count only)

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    def reset(self) -> None:
        """A new page begins: its byte count starts again."""
        self.used = 0

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    # ---------------------------------------------------------------- one client connection

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if self.open >= self.max_connections or self.used >= self.page_bytes:
                writer.write(UNREACHABLE)
                return
            self.open += 1
            try:
                await self._serve(reader, writer)
            finally:
                self.open -= 1
        except (OSError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (OSError, ConnectionError):
                pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        got = await asyncio.wait_for(self._read_head(reader), HEAD_SECONDS)
        if got is None:
            writer.write(BAD)
            return
        head, extra = got  # `extra`: bytes of a body, or of the tunnel, that came with the head
        line, _, rest = head.partition(b"\r\n")
        parts = line.decode("latin-1").split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            writer.write(BAD)
            return
        method, target, _ = parts
        if method.upper() == "CONNECT":
            host, port = self._split_authority(target)
            if host is None:
                writer.write(BAD)
                return
            upstream = await self._open(host, port, writer)
            if upstream is None:
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await self._pipe(reader, writer, upstream, first=extra)
            return
        url = urlsplit(target)
        if url.scheme != "http" or not url.hostname:  # an absolute http address is the only other thing a proxy is asked for
            writer.write(BAD if url.scheme == "" else REFUSAL)
            return
        try:
            port = 80 if url.port is None else url.port  # an explicit port 0 is a port, and not one that is served
        except ValueError:
            writer.write(BAD)
            return
        upstream = await self._open(url.hostname, port, writer)
        if upstream is None:
            return
        path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        headers = [h for h in rest.decode("latin-1").split("\r\n") if h and h.split(":", 1)[0].strip().lower() not in HOP_BY_HOP]
        forwarded = "\r\n".join([f"{method} {path} HTTP/1.1", *headers, "Connection: close"]).encode("latin-1") + b"\r\n\r\n"
        await self._pipe(reader, writer, upstream, first=forwarded + extra)

    @staticmethod
    async def _read_head(reader: asyncio.StreamReader) -> tuple[bytes, bytes] | None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = await reader.read(4096)
            if not chunk:
                return None
            data += chunk
            if len(data) > HEAD_LIMIT:
                return None
        head, _, extra = data.partition(b"\r\n\r\n")
        return head, extra

    @staticmethod
    def _split_authority(text: str) -> tuple[str | None, int]:
        host, sep, port = text.rpartition(":")
        if not sep or not port.isdigit():
            return None, 0
        host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
        return (host or None), int(port)

    async def _open(self, host: str, port: int, writer: asyncio.StreamWriter):
        """(reader, writer) of a connection to the checked address, or None after the refusal was sent."""
        try:
            if port not in ALLOWED_PORTS:
                raise AddressRefused("only ports 80 and 443 are fetched")
            address = await asyncio.to_thread(resolve_public, host, port, self.resolver)
        except (AddressRefused, OSError, UnicodeError):  # a name that does not resolve is refused the same way
            self.refused += 1
            writer.write(REFUSAL)
            return None
        try:
            return await asyncio.wait_for(self.connector(address, port), CONNECT_SECONDS)
        except (OSError, asyncio.TimeoutError):
            writer.write(UNREACHABLE)
            return None

    async def _pipe(self, client_reader, client_writer, upstream, *, first: bytes = b"") -> None:
        upstream_reader, upstream_writer = upstream
        through = [0]

        async def copy(source, target, preface=b""):
            try:
                if preface:
                    target.write(preface)
                    await target.drain()
                while True:
                    data = await asyncio.wait_for(source.read(65536), self.idle_s)
                    if not data:
                        break
                    through[0] += len(data)
                    self.used += len(data)
                    if through[0] > self.connection_bytes or self.used > self.page_bytes:
                        break
                    target.write(data)
                    await target.drain()
            except (OSError, asyncio.TimeoutError, ConnectionError):
                pass
            finally:
                try:
                    target.close()
                except OSError:
                    pass

        tasks = {asyncio.create_task(copy(client_reader, upstream_writer, first)), asyncio.create_task(copy(upstream_reader, client_writer))}
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        try:
            upstream_writer.close()
        except OSError:
            pass
