"""Reaching onion services: an HTTP client that speaks only to .onion hosts, through Tor.

``ctx.http`` cannot reach an onion service: it resolves a name itself and
refuses everything but public addresses. :func:`create_onion_client` builds
the same guarded client (scheme check, per-host rate limit, 5 MB cap,
Nightloom's ``User-Agent``, no proxies from the environment) on another
network backend:

- :class:`OnionNetworkBackend` opens every connection through Tor's SOCKS5
  port (:class:`~nightloom_shuttle_darkweb.config.TorProxy`) and hands Tor
  the **name**, so nothing is resolved locally and the worker never connects
  anywhere but the proxy.
- **Onion only.** A host that is not a v3 .onion name is refused twice: by
  :class:`OnionOnlyTransport` before the request is sent (redirects
  included) and by the backend before it connects. This client is therefore
  no way around the SSRF guard, and never an anonymous route to the ordinary
  web. The ``tor`` Compose service refuses such requests as well
  (``OnionTrafficOnly``).

An unreachable proxy is :class:`TorUnavailableError`; an onion service Tor
cannot reach is an ordinary ``httpx.ConnectError``.
"""

from collections.abc import Iterable

import httpcore
import httpx

from nightloom_sdk.http import (
    DestinationNotAllowedError,
    GuardedHTTPTransport,
    GuardedNetworkBackend,
    ShuttleHttpClient,
    create_http_client,
)
from nightloom_sdk.meta import ShuttleMeta
from nightloom_sdk.ratelimit import HostRateLimiter
from nightloom_shuttle_darkweb.config import TorProxy, is_onion_host

SOCKS_VERSION = 5
_NO_AUTHENTICATION = b"\x05\x01\x00"
_CONNECT_TO_NAME = b"\x05\x01\x00\x03"
# Bytes that follow a reply's four-byte head, by address type (a name sends its length).
_REPLY_TAIL = {1: 4 + 2, 4: 16 + 2}
NOT_ONION = "The dark web Shuttle only connects to .onion hosts."


class TorUnavailableError(httpx.ConnectError):
    """The Tor proxy did not accept the connection (not running, or not Tor)."""


async def _read_exact(
    stream: httpcore.AsyncNetworkStream, count: int, limit: float | None
) -> bytes:
    data = b""
    while len(data) < count:
        chunk = await stream.read(count - len(data), limit)
        if not chunk:
            raise httpcore.ConnectError("The Tor proxy closed the connection.")
        data += chunk
    return data


async def socks5_connect(
    stream: httpcore.AsyncNetworkStream, host: str, port: int, limit: float | None
) -> None:
    """Ask the SOCKS5 proxy on ``stream`` to connect to ``host`` (a name) and ``port``."""
    await stream.write(_NO_AUTHENTICATION, limit)
    if await _read_exact(stream, 2, limit) != bytes((SOCKS_VERSION, 0)):
        raise httpcore.ConnectError("The Tor proxy did not accept the SOCKS5 greeting.")
    name = host.encode("ascii")
    await stream.write(
        _CONNECT_TO_NAME + bytes((len(name),)) + name + port.to_bytes(2, "big"), limit
    )
    head = await _read_exact(stream, 4, limit)
    if head[0] != SOCKS_VERSION or head[1] != 0:
        raise httpcore.ConnectError(
            f"Tor could not reach the onion service (SOCKS reply {head[1]})."
        )
    tail = _REPLY_TAIL.get(head[3])
    if tail is None:
        tail = (await _read_exact(stream, 1, limit))[0] + 2
    await _read_exact(stream, tail, limit)


class OnionNetworkBackend(GuardedNetworkBackend):
    """Connects to .onion hosts only, through Tor's SOCKS5 port. Nothing is resolved here."""

    def __init__(
        self, proxy: TorProxy, *, inner: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        super().__init__(inner=inner)
        self._proxy = proxy

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore's interface
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if not is_onion_host(host):
            raise DestinationNotAllowedError(NOT_ONION)
        try:
            stream = await self._inner.connect_tcp(
                self._proxy.host, self._proxy.port, timeout, None, socket_options
            )
        except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
            raise TorUnavailableError("The Tor proxy is not reachable.") from exc
        try:
            await socks5_connect(stream, host.lower(), port, timeout)
        except BaseException:
            await stream.aclose()
            raise
        return stream


class OnionOnlyTransport(httpx.AsyncBaseTransport):
    """Refuses every request, redirects included, whose host is not a .onion name."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not is_onion_host(request.url.host):
            raise DestinationNotAllowedError(NOT_ONION, request=request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def create_onion_client(
    meta: ShuttleMeta,
    proxy: TorProxy,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    limiter: HostRateLimiter | None = None,
) -> ShuttleHttpClient:
    """The guarded client of one run, reaching .onion hosts through ``proxy``.

    ``transport`` replaces Tor (tests); the onion-only check, the scheme
    check, the rate limit and the size cap still apply on top of it.
    """
    inner = transport or GuardedHTTPTransport(OnionNetworkBackend(proxy))
    return create_http_client(meta, transport=OnionOnlyTransport(inner), limiter=limiter)


__all__ = [
    "NOT_ONION",
    "OnionNetworkBackend",
    "OnionOnlyTransport",
    "TorUnavailableError",
    "create_onion_client",
    "socks5_connect",
]
