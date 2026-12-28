"""SSRF guard: rules on addresses and URLs, and behaviour against real local sockets."""

import asyncio
import socket

import httpcore
import pytest

from app.egress import KEEP_BODY, Allow, BlockedDestination, Sender, check_ip, check_url

NONE = Allow("")


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.1",
        "100.64.0.1",  # carrier-grade NAT
        "169.254.169.254",  # cloud metadata
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fc00::1",
        "fe80::1%eth0",
        "::ffff:127.0.0.1",  # IPv4 inside IPv6
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
    ],
)
def test_non_public_addresses_are_blocked(ip):
    with pytest.raises(BlockedDestination):
        check_ip(ip, "evil.example", NONE)


@pytest.mark.parametrize("ip", ["1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_pass(ip):
    check_ip(ip, "example.com", NONE)


def test_allow_list_opens_private_hosts_but_never_metadata():
    allow = Allow("receiver, 10.1.0.0/16")
    check_ip("172.18.0.5", "receiver", allow)
    check_ip("10.1.2.3", "other", allow)
    with pytest.raises(BlockedDestination):
        check_ip("10.2.0.1", "other", allow)
    with pytest.raises(BlockedDestination, match="never allowed"):
        check_ip("169.254.169.254", "receiver", Allow("receiver,169.254.0.0/16"))


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hook",  # public host without TLS
        "ftp://example.com/",
        "file:///etc/passwd",
        "https://user:pw@example.com/",
        "https:///nohost",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://169.254.169.254/latest/meta-data/",
        "https://example.com:99999/",
        "http://receiver.evil.com/",
    ],
)
def test_bad_urls(url):
    with pytest.raises(BlockedDestination):
        check_url(url, Allow("receiver"))


def test_good_urls():
    check_url("https://example.com/hook?x=1", NONE)
    check_url("http://receiver:9000/hook", Allow("receiver"))
    check_url("http://10.1.2.3/hook", Allow("10.0.0.0/8"))


class Server:
    """A raw TCP server that sends a fixed answer, so odd behaviour is easy to produce."""

    def __init__(self, answer: bytes, stall: bool = False) -> None:
        self.answer, self.stall, self.requests = answer, stall, []

    async def __aenter__(self) -> "Server":
        async def on_connect(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            self.requests.append(await r.readuntil(b"\r\n\r\n"))
            w.write(self.answer)
            await w.drain()
            if self.stall:
                await asyncio.sleep(30)
            w.close()

        self.server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_: object) -> None:
        self.server.close()


async def post(sender: Sender, url: str, timeout: float = 2) -> object:  # noqa: ASYNC109
    try:
        return await sender.post(url, {"content-type": "text/plain"}, b"hi", timeout)
    finally:
        await sender.aclose()


async def test_name_that_resolves_to_loopback_is_blocked_before_connecting(monkeypatch):
    """DNS rebinding: the check happens on the address we connect to, not on an earlier lookup."""
    async with Server(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n") as srv:

        async def lie(host, port, **_):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lie)
        with pytest.raises(BlockedDestination, match="non-public"):
            await post(Sender(NONE), f"https://innocent.example:{srv.port}/")
        assert srv.requests == []


async def test_one_private_address_among_public_ones_blocks_the_host(monkeypatch):
    async def mixed(host, port, **_):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ("1.1.1.1", "10.0.0.1")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", mixed)
    with pytest.raises(BlockedDestination):
        await post(Sender(NONE), "https://mixed.example/")


async def test_redirect_is_returned_not_followed():
    answer = b"HTTP/1.1 302 Found\r\nlocation: http://169.254.169.254/\r\ncontent-length: 0\r\n\r\n"
    async with Server(answer) as srv:
        res = await post(Sender(Allow("localhost")), f"http://localhost:{srv.port}/")
        assert res.status == 302 and len(srv.requests) == 1
        assert f"host: localhost:{srv.port}".encode() in srv.requests[0].lower()


async def test_big_answer_is_cut_and_retry_after_is_read():
    big = b"HTTP/1.1 503 Busy\r\nretry-after: 7\r\ncontent-length: 5000000\r\n\r\n" + b"x" * 5_000_000
    async with Server(big) as srv:
        res = await post(Sender(Allow("127.0.0.1/32")), f"http://127.0.0.1:{srv.port}/")
        assert (res.status, len(res.body), res.retry_after_s) == (503, KEEP_BODY, 7.0)


async def test_silent_receiver_times_out():
    async with Server(b"", stall=True) as srv:
        with pytest.raises(TimeoutError):
            await post(Sender(Allow("localhost")), f"http://localhost:{srv.port}/", timeout=0.3)


async def test_status_counts_even_if_the_body_never_ends():
    async with Server(b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\n\r\npartial", stall=True) as srv:
        res = await post(Sender(Allow("localhost")), f"http://localhost:{srv.port}/", timeout=1)
        assert (res.status, res.body) == (200, "partial")


async def test_unknown_host_is_a_retryable_connection_error():
    with pytest.raises(httpcore.ConnectError, match="cannot resolve"):
        await post(Sender(NONE), "https://does-not-exist.invalid/")
