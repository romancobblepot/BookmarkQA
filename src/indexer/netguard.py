"""Keeps the worker's fetches on the public internet (crawler_architecture.md 11.96).

The URL worker fetches addresses that users send. On AWS Fargate the task's credentials are served at the link-local address
169.254.170.2 and the VPC's own services sit on private addresses, so a user must not be able to point the worker at them.

`GuardedTransport` is an httpx transport that, for every request, including every redirect hop (the client sends each hop through the
transport):
  - allows only http and https, only on ports 80 and 443;
  - resolves the host itself, refuses the request if ANY resolved address is not public (private, loopback, link-local, shared
    100.64.0.0/10, multicast, reserved, IPv6 unique-local, and the IPv6 forms that embed an IPv4 address: ::ffff:a.b.c.d, 64:ff9b::/96,
    2002::/16 and 2001::/32), and then connects to the address it checked, so that the name cannot resolve to another address between
    the check and the connection. TLS still uses the host name (SNI and certificate check);
  - never mutates the request it was given, so a response still reports the URL as the user wrote it.

Names such as `localhost` or `2130706433` resolve to loopback and are refused the same way: every host goes through the resolver.

Not covered here: the curl_cffi rung (curl_cffi 0.17.1 cannot be told which address to use) and the headless browser rung; the worker
does not use them (11.96).
"""

import asyncio
import ipaddress
import socket
from collections.abc import Callable

import httpx

ALLOWED_PORTS = (80, 443)
EMBEDDING_RANGES = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "2002::/16", "2001::/32"))


class AddressRefused(Exception):
    """The request would go to an address the worker must not reach. The message never includes the address."""


def public_address(text: str) -> bool:
    ip = ipaddress.ip_address(text.partition("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return public_address(str(ip.ipv4_mapped))
        if any(ip in net for net in EMBEDDING_RANGES):
            return False
    return ip.is_global and not ip.is_multicast


def resolve_public(host: str, port: int, resolver: Callable = socket.getaddrinfo) -> str:
    """The address to connect to; AddressRefused unless every address the name has is public."""
    found = {item[4][0] for item in resolver(host, port, type=socket.SOCK_STREAM)}
    if not found or not all(public_address(address) for address in found):
        raise AddressRefused("the address is not on the public internet")
    return sorted(found, key=lambda address: (":" in address, address))[0]  # IPv4 first: a task or container with no IPv6 route cannot use the site's IPv6 address (11.198)


class GuardedTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport | None = None, resolver: Callable = socket.getaddrinfo) -> None:
        self.inner, self.resolver = inner or httpx.AsyncHTTPTransport(), resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ("http", "https"):
            raise AddressRefused("only http and https addresses are fetched")
        port = url.port or (443 if url.scheme == "https" else 80)
        if port not in ALLOWED_PORTS:
            raise AddressRefused("only ports 80 and 443 are fetched")
        address = await asyncio.to_thread(resolve_public, url.host, port, self.resolver)
        extensions = {**request.extensions, **({"sni_hostname": url.host} if url.scheme == "https" else {})}
        pinned = httpx.Request(request.method, url.copy_with(host=address), headers=request.headers, stream=request.stream,
                               extensions=extensions)
        return await self.inner.handle_async_request(pinned)

    async def aclose(self) -> None:
        await self.inner.aclose()
