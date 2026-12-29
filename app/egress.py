"""The only place that sends HTTP requests to user-supplied URLs.

SSRF (server-side request forgery): somebody registers http://169.254.169.254/ or http://redis:6379/ as a
destination and makes OUR server talk to machines they cannot reach themselves. Rules here:

- https only, except for hosts the operator listed in HOOKDRILL_EGRESS_ALLOW;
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
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

IP = ipaddress.IPv4Address | ipaddress.IPv6Address
KEEP_BODY = 1024
IPV4_AT_THE_END = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "::ffff:0:0:0/96", "::/96")]


class BlockedDestination(Exception):
    """The URL or the address behind it is not allowed. Retrying does not help."""


class NoConnection(Exception):
    """No HTTP answer: unknown host, refused, or the connection broke. The receiver may still have done the work."""


class Allow:
    """HOOKDRILL_EGRESS_ALLOW: host names ("receiver") and networks ("10.0.0.0/8"), comma-separated."""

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
    """An IPv6 address can carry an IPv4 one inside (::ffff:127.0.0.1, ::127.0.0.1, 64:ff9b::7f00:1, 2002:7f00:1::)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip.sixtofour:
            return ip.sixtofour
        if any(ip in n for n in IPV4_AT_THE_END) and int(ip) > 1:  # 0 and 1 are :: and ::1
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_public(address: str) -> bool:
    ip = _embedded(ipaddress.ip_address(address.split("%")[0]))
    # The internet uses only 2000::/3 of IPv6. Everything else, such as the old fec0::/10, is refused.
    return ip.is_global and (ip.version == 4 or ip in ipaddress.ip_network("2000::/3"))


def check_ip(address: str, host: str, allow: Allow) -> None:
    ip = _embedded(ipaddress.ip_address(address.split("%")[0]))
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:  # includes cloud metadata, 169.254.169.254
        raise BlockedDestination(f"{host} resolves to {ip}, which is never allowed")
    if not is_public(address) and host.lower() not in allow.hosts and not allow.net(ip):
        raise BlockedDestination(f"{host} resolves to the non-public address {ip} (see HOOKDRILL_EGRESS_ALLOW)")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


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
    if host.replace(".", "").isdigit() and not _is_ip(host):
        # 2130706433 and 127.1 are old ways to write 127.0.0.1; no honest URL looks like that.
        raise BlockedDestination(f"{host} is not a valid host name or address")
    trusted = host.lower() in allow.hosts
    with contextlib.suppress(ValueError):  # ValueError = a name, not a literal address
        ip = ipaddress.ip_address(host)
        check_ip(host, host, allow)
        trusted = trusted or allow.net(ip)
    if u.scheme == "http" and not trusted:
        raise BlockedDestination("plain http is only allowed for hosts in HOOKDRILL_EGRESS_ALLOW")


class Guard(AbstractResolver):
    """Looks names up for aiohttp, and has the last word on every address before a socket is opened."""

    def __init__(self, allow: Allow, pin: bool = False) -> None:
        self.allow = allow
        self.approved: set[str] = set()
        # pin: the first answer from DNS counts for the whole life of this object (used by the simulator).
        self.pinned: dict[str, list[str]] | None = {} if pin else None

    async def resolve(self, host: str, port: int = 0, family: Any = socket.AF_UNSPEC) -> list[ResolveResult]:
        addresses = self.pinned.get(host, []) if self.pinned is not None else []
        if not addresses:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError as e:
                raise NoConnection(f"cannot resolve {host}") from e
            addresses = list(dict.fromkeys(str(i[4][0]) for i in infos))
        for a in addresses:
            check_ip(a, host, self.allow)
        if self.pinned is not None:
            self.pinned[host] = addresses
        if len(self.approved) > 10_000:
            self.approved.clear()
        self.approved.update(addresses)
        return [
            ResolveResult(
                hostname=host,
                host=a,
                port=port,
                family=socket.AF_INET6 if ":" in a else socket.AF_INET,
                proto=0,
                flags=socket.AI_NUMERICHOST,
            )
            for a in addresses
        ]

    def open_socket(self, addr_info: Any) -> socket.socket:
        """aiohttp calls this with the final address, whatever way it got there: also for a URL with an IP address
        in it, which is never resolved."""
        family, type_, proto, _, address = addr_info
        if str(address[0]) not in self.approved:
            check_ip(str(address[0]), str(address[0]), self.allow)
        return socket.socket(family, type_, proto)

    async def close(self) -> None:
        pass


@dataclass(frozen=True)
class HttpResult:
    status: int
    body: str
    retry_after_s: float | None
    duration_ms: int


def _same_bytes(value: str) -> str:
    """Header values were read as latin-1 and are written as UTF-8; keep the original bytes where possible."""
    return value if value.isascii() else value.encode("latin-1", "replace").decode("utf-8", "replace")


class Sender:
    def __init__(self, allow: Allow, max_connections: int = 100, pin: bool = False) -> None:
        self.allow, self.max_connections = allow, max_connections
        self.guard = Guard(allow, pin)
        self._session: aiohttp.ClientSession | None = None

    def session(self) -> aiohttp.ClientSession:
        if self._session is None:  # created on first use: aiohttp needs a running event loop
            self._session = aiohttp.ClientSession(
                # TLS certificates are checked against the host NAME, although we connect to a checked IP.
                connector=aiohttp.TCPConnector(
                    resolver=self.guard,
                    socket_factory=self.guard.open_socket,
                    use_dns_cache=False,
                    limit=self.max_connections,
                    keepalive_timeout=4,  # less than the 5 s after which Node.js closes an idle connection
                ),
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=None),
                auto_decompress=False,
                skip_auto_headers=("user-agent", "accept", "accept-encoding", "content-type"),
            )
        return self._session

    async def post(self, url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> HttpResult:
        return await self.request("POST", url, headers, body, timeout_s)

    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | AsyncIterator[bytes] | None,
        timeout_s: float,
        keep: int = KEEP_BODY,
    ) -> HttpResult:
        """Raises BlockedDestination, TimeoutError or NoConnection; any HTTP status is a normal result."""
        check_url(url, self.allow)
        t0 = time.perf_counter()
        head = {k: _same_bytes(v) for k, v in headers.items()}
        try:
            async with (
                asyncio.timeout(timeout_s) as deadline,
                self.session().request(method, url, headers=head, data=body, allow_redirects=False) as res,
            ):
                # The status decides success, so the deadline ends here: a slow or broken answer BODY must not
                # turn a 200 into a retry. The body is only a debugging aid and gets its own short limit.
                deadline.reschedule(None)
                kept = bytearray()
                with contextlib.suppress(TimeoutError, aiohttp.ClientError):
                    async with asyncio.timeout(2):
                        async for chunk in res.content.iter_any():
                            kept.extend(chunk)
                            if len(kept) >= keep:
                                break
                retry_after = res.headers.get("retry-after", "")
                return HttpResult(
                    status=res.status,
                    body=bytes(kept[:keep]).decode("utf-8", "replace").replace("\x00", ""),
                    retry_after_s=float(retry_after) if retry_after.isascii() and retry_after.isdigit() else None,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
        except (aiohttp.ClientError, OSError) as e:
            if isinstance(e, TimeoutError):
                raise
            raise NoConnection(f"{type(e).__name__}: {e}") from e

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
