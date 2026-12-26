"""The headless browser's network guard (crawler_architecture.md 11.196 H1): real sockets, a fake resolver and a fake connector."""
import asyncio
import socket

import pytest

from indexer import browserproxy
from indexer.browserproxy import GuardedProxy

PUBLIC = "93.184.216.34"
NAMES = {
    "site.example": [PUBLIC],
    "other.example": ["8.8.8.8"],
    "loopback.example": ["127.0.0.1"],
    "metadata.example": ["169.254.170.2"],
    "private.example": ["10.0.0.5"],
    "shared.example": ["100.64.0.1"],
    "v6.example": ["::1"],
    "mapped.example": ["::ffff:10.0.0.1"],
    "mixed.example": [PUBLIC, "192.168.1.9"],
}


def resolver(host, port, type=None):
    if host == "gone.example":
        raise socket.gaierror("no such name")
    return [(None, None, None, None, (address, port)) for address in NAMES.get(host, [host])]  # an address typed as a name resolves to itself


def run(scenario):
    return asyncio.run(scenario())


class Origin:
    """A stand-in for a site: answers what the test says, remembers what it was sent."""

    def __init__(self, reply=b"", echo=False):
        self.reply, self.echo, self.received, self.server, self.port = reply, echo, b"", None, 0

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer):
        try:
            if self.echo:
                while data := await reader.read(1024):
                    writer.write(data)
                    await writer.drain()
            else:
                self.received = await reader.readuntil(b"\r\n\r\n")
                writer.write(self.reply)
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


def make(origin, **options):
    calls = []

    async def connector(address, port):
        calls.append((address, port))
        return await asyncio.open_connection("127.0.0.1", origin.port)

    return GuardedProxy(resolver, connector, **options), calls


async def talk(port, data, *, then=None, read=65536):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    got = await asyncio.wait_for(reader.read(read), 5)
    more = b""
    if then is not None:
        writer.write(then)
        await writer.drain()
        more = await asyncio.wait_for(reader.read(read), 5)
    writer.close()
    return got, more


def connect(target):
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()


def test_https_is_tunnelled_to_the_address_that_was_checked_and_the_bytes_pass_untouched():
    async def scenario():
        origin = Origin(echo=True)
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            first, second = await talk(port, connect("site.example:443"), then=b"\x16\x03\x01 a tls hello")
        finally:
            await proxy.close()
            await origin.stop()
        return first, second, calls

    first, second, calls = run(scenario)
    assert first.startswith(b"HTTP/1.1 200") and second == b"\x16\x03\x01 a tls hello"
    assert calls == [(PUBLIC, 443)]  # it connected to the address it checked, not to the name


@pytest.mark.parametrize("name", ["loopback.example", "metadata.example", "private.example", "shared.example", "v6.example", "mapped.example", "mixed.example",
                                  "127.0.0.1", "169.254.170.2", "10.1.2.3", "192.168.0.1", "0.0.0.0", "gone.example"])
def test_a_host_that_is_not_wholly_public_is_refused_and_nothing_is_connected_to(name):
    async def scenario():
        origin = Origin()
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            https, _ = await talk(port, connect(f"{name}:443"))
            plain, _ = await talk(port, f"GET http://{name}/x HTTP/1.1\r\nHost: {name}\r\n\r\n".encode())
        finally:
            await proxy.close()
            await origin.stop()
        return https, plain, calls, proxy.refused

    https, plain, calls, refused = run(scenario)
    assert https.startswith(b"HTTP/1.1 403") and plain.startswith(b"HTTP/1.1 403")
    assert calls == [] and refused == 2
    for answer in (https, plain):
        assert b"the address is not on the public internet" in answer and name.encode() not in answer  # the reply never repeats the address


def test_an_ipv6_literal_is_refused_too():
    async def scenario():
        origin = Origin()
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, connect("[::1]:443"))
        finally:
            await proxy.close()
            await origin.stop()
        return answer, calls

    answer, calls = run(scenario)
    assert answer.startswith(b"HTTP/1.1 403") and calls == []


@pytest.mark.parametrize("target", ["site.example:22", "site.example:8080", "site.example:0", "site.example:65535", "site.example:25"])
def test_only_ports_80_and_443_are_served(target):
    async def scenario():
        origin = Origin()
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, connect(target))
            plain, _ = await talk(port, f"GET http://{target}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        finally:
            await proxy.close()
            await origin.stop()
        return answer, plain, calls

    answer, plain, calls = run(scenario)
    assert answer.startswith(b"HTTP/1.1 403") and plain.startswith(b"HTTP/1.1 403") and calls == []


def test_a_plain_http_request_is_sent_on_in_the_form_a_site_expects_without_the_proxy_headers():
    async def scenario():
        origin = Origin(reply=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, b"GET http://site.example/a/b?x=1&y=2 HTTP/1.1\r\nHost: site.example\r\nProxy-Connection: keep-alive\r\n"
                                         b"Accept: */*\r\nConnection: keep-alive\r\n\r\n")
        finally:
            await proxy.close()
            await origin.stop()
        return answer, origin.received, calls

    answer, received, calls = run(scenario)
    assert answer.endswith(b"ok") and calls == [(PUBLIC, 80)]
    lines = received.decode().split("\r\n")
    assert lines[0] == "GET /a/b?x=1&y=2 HTTP/1.1"
    assert "Accept: */*" in lines and "Host: site.example" in lines and "Connection: close" in lines
    assert not any(line.lower().startswith(("proxy-connection", "connection: keep")) for line in lines)


@pytest.mark.parametrize("request_text", [
    "GET /just/a/path HTTP/1.1\r\nHost: site.example\r\n\r\n",
    "GET ftp://site.example/ HTTP/1.1\r\n\r\n",
    "GET https://site.example/ HTTP/1.1\r\n\r\n",
    "GET file:///etc/passwd HTTP/1.1\r\n\r\n",
    "NONSENSE\r\n\r\n",
    "CONNECT site.example HTTP/1.1\r\n\r\n",
    "CONNECT :443 HTTP/1.1\r\n\r\n",
    "GET http://site.example:notaport/ HTTP/1.1\r\n\r\n",
])
def test_anything_that_is_not_a_connect_or_an_absolute_http_request_is_refused(request_text):
    async def scenario():
        origin = Origin()
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, request_text.encode())
        finally:
            await proxy.close()
            await origin.stop()
        return answer, calls

    answer, calls = run(scenario)
    assert answer[:12] in (b"HTTP/1.1 400", b"HTTP/1.1 403") and calls == []


def test_a_head_larger_than_16_kb_is_refused():
    async def scenario():
        origin = Origin()
        await origin.start()
        proxy, calls = make(origin)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, b"GET http://site.example/ HTTP/1.1\r\n" + b"X: " + b"a" * 20000 + b"\r\n\r\n")
        finally:
            await proxy.close()
            await origin.stop()
        return answer, calls

    answer, calls = run(scenario)
    assert answer.startswith(b"HTTP/1.1 400") and calls == []


def test_two_connections_at_once_do_not_mix_their_bytes():
    async def scenario():
        origin = Origin(echo=True)
        await origin.start()
        proxy, _ = make(origin)
        port = await proxy.start()
        try:
            results = await asyncio.gather(*(talk(port, connect("site.example:443"), then=f"payload-{n}".encode() * 50) for n in range(8)))
        finally:
            await proxy.close()
            await origin.stop()
        return results

    for n, (first, second) in enumerate(run(scenario)):
        assert first.startswith(b"HTTP/1.1 200") and second.startswith(f"payload-{n}".encode()) and second.count(b"payload-") == second.count(f"payload-{n}".encode())


def test_an_unreachable_site_is_a_502_without_the_address():
    async def scenario():
        async def broken(address, port):
            raise ConnectionRefusedError(f"{address} refused")

        proxy = GuardedProxy(resolver, broken)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, connect("site.example:443"))
        finally:
            await proxy.close()
        return answer

    answer = run(scenario)
    assert answer.startswith(b"HTTP/1.1 502") and PUBLIC.encode() not in answer


def test_a_connection_is_cut_when_it_carries_more_than_its_limit_and_a_page_when_it_carries_more_than_its_limit():
    async def scenario():
        origin = Origin(reply=b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 5000)
        await origin.start()
        proxy, _ = make(origin, connection_bytes=1000)
        port = await proxy.start()
        try:
            answer, _ = await talk(port, b"GET http://site.example/ HTTP/1.1\r\nHost: site.example\r\n\r\n", read=100000)
        finally:
            await proxy.close()
            await origin.stop()
        # a page budget: spent, the next connection is refused until reset()
        origin = Origin(echo=True)
        await origin.start()
        proxy, _ = make(origin, page_bytes=100)
        port = await proxy.start()
        try:
            await talk(port, connect("site.example:443"), then=b"y" * 500)
            spent, _ = await talk(port, connect("site.example:443"))
            proxy.reset()
            after, _ = await talk(port, connect("site.example:443"))
        finally:
            await proxy.close()
            await origin.stop()
        return answer, spent, after

    answer, spent, after = run(scenario)
    assert len(answer) < 5000
    assert spent.startswith(b"HTTP/1.1 502") and after.startswith(b"HTTP/1.1 200")


def test_connections_over_the_limit_are_refused_and_a_silent_connection_is_closed():
    async def scenario():
        origin = Origin(echo=True)
        await origin.start()
        proxy, _ = make(origin, max_connections=1, idle_s=0.3)
        port = await proxy.start()
        try:
            first_reader, first_writer = await asyncio.open_connection("127.0.0.1", port)
            first_writer.write(connect("site.example:443"))
            await first_writer.drain()
            await first_reader.read(100)
            second, _ = await talk(port, connect("site.example:443"))
            silence = await asyncio.wait_for(first_reader.read(100), 3)  # nothing is sent: the proxy closes it after idle_s
            first_writer.close()
        finally:
            await proxy.close()
            await origin.stop()
        return second, silence

    second, silence = run(scenario)
    assert second.startswith(b"HTTP/1.1 502") and silence == b""


def test_the_limits_are_the_documented_ones():
    assert (browserproxy.MAX_CONNECTIONS, browserproxy.CONNECTION_BYTES, browserproxy.PAGE_BYTES, browserproxy.HEAD_LIMIT) == (64, 40 * 1024 * 1024, 120 * 1024 * 1024, 16384)


def test_a_site_with_both_ipv4_and_ipv6_is_reached_over_ipv4_and_only_checked_addresses_are_used():
    from indexer.netguard import AddressRefused, resolve_public

    def both(host, port, type=None):
        return [(None, None, None, None, (address, port)) for address in ("2600:9000:2658:6600:17:b174:6d00:93a1", "52.84.206.109", "52.84.206.43")]

    assert resolve_public("site.example", 443, both) == "52.84.206.109"  # the IPv6 address sorts first as text, but a task with no IPv6 route cannot use it

    def only_v6(host, port, type=None):
        return [(None, None, None, None, ("2600:9000:2658:6600:17:b174:6d00:93a1", port))]

    assert resolve_public("site.example", 443, only_v6) == "2600:9000:2658:6600:17:b174:6d00:93a1"

    def v6_private_among_public_v4(host, port, type=None):
        return [(None, None, None, None, (address, port)) for address in ("52.84.206.109", "fd00::1")]

    with pytest.raises(AddressRefused):  # still every address must be public, whichever is chosen
        resolve_public("site.example", 443, v6_private_among_public_v4)
