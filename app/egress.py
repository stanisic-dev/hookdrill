"""The only place that sends HTTP requests to user-supplied URLs.

SSRF (server-side request forgery): somebody registers http://169.254.169.254/ or http://redis:6379/ as a
destination and makes OUR server talk to machines they cannot reach themselves. Rules here:

- https only, except for hosts the operator listed in SURGE_EGRESS_ALLOW;
- the host name is resolved by us, EVERY returned address must be public, and we connect to the checked address
  itself. Checking the name and letting the HTTP client resolve it again would leave a gap: DNS could
  answer differently the second time ("DNS rebinding");
- redirects are not followed (a public host could redirect to a private one) and count as failures;
- the whole exchange has one deadline and only the first bytes of the answer are kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
import ssl
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpcore

IP = ipaddress.IPv4Address | ipaddress.IPv6Address
KEEP_BODY = 1024


class BlockedDestination(Exception):
    """The URL or the address behind it is not allowed. Retrying does not help."""


class Allow:
    """SURGE_EGRESS_ALLOW: host names ("receiver") and networks ("10.0.0.0/8"), comma-separated."""

    def __init__(self, spec: str) -> None:
        self.hosts: set[str] = set()
        self.nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for part in (p.strip().lower() for p in spec.split(",")):
            if not part:
                continue
            try:
                self.nets.append(ipaddress.ip_network(part))
            except ValueError:
                self.hosts.add(part)

    def net(self, ip: IP) -> bool:
        return any(ip in n for n in self.nets)


def _embedded(ip: IP) -> IP:
    """An IPv6 address can carry an IPv4 one inside (::ffff:127.0.0.1, 64:ff9b::7f00:1, 2002:7f00:1::)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip.sixtofour:
            return ip.sixtofour
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def check_ip(address: str, host: str, allow: Allow) -> None:
    ip = _embedded(ipaddress.ip_address(address.split("%")[0]))
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:  # includes cloud metadata, 169.254.169.254
        raise BlockedDestination(f"{host} resolves to {ip}, which is never allowed")
    if not ip.is_global and host.lower() not in allow.hosts and not allow.net(ip):
        raise BlockedDestination(f"{host} resolves to the non-public address {ip} (see SURGE_EGRESS_ALLOW)")


def check_url(url: str, allow: Allow) -> None:
    """Checks that need no DNS: used when a destination is saved, so mistakes show up immediately."""
    try:
        u = urlsplit(url)
        host, _ = u.hostname, u.port
    except ValueError as e:
        raise BlockedDestination(f"invalid URL: {e}") from e
    if u.scheme not in ("http", "https") or not host:
        raise BlockedDestination("URL must start with https:// (or http:// for an allowed private host)")
    if u.username or u.password:
        raise BlockedDestination("URL must not contain a user name or password")
    trusted = host.lower() in allow.hosts
    with contextlib.suppress(ValueError):  # ValueError = a name, not a literal address
        ip = ipaddress.ip_address(host)
        check_ip(host, host, allow)
        trusted = trusted or allow.net(ip)
    if u.scheme == "http" and not trusted:
        raise BlockedDestination("plain http is only allowed for hosts in SURGE_EGRESS_ALLOW")


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Opens TCP connections for httpcore, but only to addresses that passed check_ip."""

    def __init__(self, allow: Allow) -> None:
        self.allow = allow
        self.inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - the signature is defined by httpcore
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise httpcore.ConnectError(f"cannot resolve {host}") from e
        addresses = list(dict.fromkeys(str(i[4][0]) for i in infos))
        for a in addresses:
            check_ip(a, host, self.allow)
        error: Exception | None = None
        for a in addresses:
            try:
                return await self.inner.connect_tcp(a, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
        raise error or httpcore.ConnectError(f"no address for {host}")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise BlockedDestination("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@dataclass(frozen=True)
class HttpResult:
    status: int
    body: str
    retry_after_s: float | None
    duration_ms: int


class Sender:
    def __init__(self, allow: Allow, max_connections: int = 100) -> None:
        self.allow = allow
        # TLS certificates are checked against the host NAME, although we connect to a checked IP.
        self.pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=max_connections,
            max_keepalive_connections=20,
            keepalive_expiry=30,
            network_backend=GuardedBackend(allow),
        )

    async def post(self, url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> HttpResult:
        """Raises BlockedDestination, TimeoutError or httpcore errors; any HTTP status is a normal result."""
        check_url(url, self.allow)
        t0 = time.perf_counter()
        raw = [(k.encode(), v.encode("latin-1", "replace")) for k, v in headers.items()]
        async with (
            asyncio.timeout(timeout_s) as deadline,
            self.pool.stream("POST", url, headers=raw, content=body) as res,
        ):
            # The status decides success, so the deadline ends here: a slow or broken answer BODY must not
            # turn a 200 into a retry. The body is only a debugging aid and gets its own short limit.
            deadline.reschedule(None)
            kept = bytearray()
            with contextlib.suppress(TimeoutError, httpcore.NetworkError, httpcore.ProtocolError):
                async with asyncio.timeout(2):
                    async for chunk in res.aiter_stream():
                        kept.extend(chunk)
                        if len(kept) >= KEEP_BODY:
                            break
            retry_after = next((v.decode("latin-1") for k, v in res.headers if k.lower() == b"retry-after"), "")
            result = HttpResult(
                status=res.status,
                body=bytes(kept[:KEEP_BODY]).decode("utf-8", "replace").replace("\x00", ""),
                retry_after_s=float(retry_after) if retry_after.isdigit() else None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
        return result

    async def aclose(self) -> None:
        await self.pool.aclose()
