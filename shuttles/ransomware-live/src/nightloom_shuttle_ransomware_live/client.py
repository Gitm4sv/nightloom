"""Asking the ransomware.live API (v2), through the Shuttle's guarded HTTP client only.

:class:`RansomwareLiveClient` wraps the ``httpx.AsyncClient`` the Shuttle gets
as ``ctx.http`` (SSRF guard, per-host rate limit, 5 MB response cap and
Nightloom's ``User-Agent``) and adds what the API needs:

- Every request goes to ``https://api.ransomware.live/v2/``: the only host
  the Shuttle contacts. The keyword is one percent-encoded path segment.
- :meth:`RansomwareLiveClient.search_victims` asks ``searchvictims/<keyword>``
  (free, no key). The search is a loose keyword match, so the Shuttle filters
  the answer itself.
- **404** means "no victim matches": an empty list. Any other 4xx, or an
  answer that is not a JSON list, is :class:`InvalidResponseError`.
- **429**: waits for ``Retry-After`` (:data:`DEFAULT_RETRY_AFTER` without
  one), at most :data:`MAX_RATE_LIMIT_WAITS` times and never longer than
  :data:`MAX_RETRY_AFTER_SECONDS`; a longer wait gives up at once.
- **5xx and network errors**: retried :data:`RETRIES` times after
  :data:`BACKOFF_SECONDS`, then :class:`SourceUnavailableError`.
- No new try starts after ``deadline`` (a monotonic time). Errors never
  quote a response.
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from nightloom_sdk.http import DestinationNotAllowedError, ResponseTooLargeError

HOST = "api.ransomware.live"
BASE_URL = f"https://{HOST}/v2/"
RETRIES = 2
# Seconds to wait before the 1st and 2nd retry.
BACKOFF_SECONDS: tuple[float, ...] = (2.0, 5.0)
RETRY_STATUSES = frozenset({500, 502, 503, 504})
MAX_RATE_LIMIT_WAITS = 2
MAX_RETRY_AFTER_SECONDS = 30.0
DEFAULT_RETRY_AFTER = 10.0
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


class RansomwareLiveError(Exception):
    """Base class of the client's errors. Messages never quote a response."""


class SourceUnavailableError(RansomwareLiveError):
    """ransomware.live did not answer usefully after every try (5xx, 429, network)."""


class InvalidResponseError(RansomwareLiveError):
    """ransomware.live answered, but not with usable data (a 4xx, not JSON, too large)."""


def retry_after_seconds(value: str | None) -> float | None:
    """``Retry-After`` as seconds (whole seconds only); ``None`` if unusable."""
    if value is None:
        return None
    text = value.strip()
    return float(text) if text.isdigit() else None


class RansomwareLiveClient:
    """ransomware.live lookups with retries. See the module docstring."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
        deadline: float | None = None,
        before_request: Callable[[], None] | None = None,
        backoff: Sequence[float] = BACKOFF_SECONDS,
    ) -> None:
        """``before_request`` runs before every try (the Shuttle's cancellation check)."""
        self._http = http
        self._sleep = sleep
        self._clock = clock
        self._deadline = deadline
        self._before_request = before_request
        self._backoff = tuple(backoff)
        self.requests = 0
        self.retries = 0
        self.rate_limited = 0

    async def search_victims(self, keyword: str) -> list[Any]:
        """The victim records ransomware.live's search returns for ``keyword``."""
        body = await self._get(f"searchvictims/{quote(keyword, safe='')}")
        if body is None:
            return []
        if not isinstance(body, list):
            raise InvalidResponseError("the answer is not a list of victims")
        return body

    def _past_deadline(self) -> bool:
        return self._deadline is not None and self._clock() >= self._deadline

    async def _get(self, path: str) -> Any | None:
        """The JSON body of ``BASE_URL + path``; ``None`` for a 404."""
        url = f"{BASE_URL}{path}"
        failure = "no try was made"
        retries = waits = 0
        while True:
            if self._before_request is not None:
                self._before_request()
            if self._past_deadline():
                raise SourceUnavailableError(f"out of time after: {failure}")
            self.requests += 1
            try:
                response = await self._http.get(
                    url, headers={"Accept": "application/json"}, timeout=REQUEST_TIMEOUT
                )
            except ResponseTooLargeError as error:
                raise InvalidResponseError("the response exceeded the size limit") from error
            except DestinationNotAllowedError as error:
                raise SourceUnavailableError("the API resolved to a refused address") from error
            except httpx.HTTPError as error:
                failure = type(error).__name__
                response = None
            if response is not None and response.status_code == httpx.codes.TOO_MANY_REQUESTS:
                failure = "HTTP 429"
                wait = retry_after_seconds(response.headers.get("Retry-After"))
                wait = DEFAULT_RETRY_AFTER if wait is None else wait
                if waits >= MAX_RATE_LIMIT_WAITS or wait > MAX_RETRY_AFTER_SECONDS:
                    raise SourceUnavailableError(failure)
                waits += 1
                self.rate_limited += 1
                await self._sleep(wait)
                continue
            if response is None or response.status_code in RETRY_STATUSES:
                if response is not None:
                    failure = f"HTTP {response.status_code}"
                if retries >= RETRIES:
                    raise SourceUnavailableError(failure)
                await self._sleep(self._backoff[min(retries, len(self._backoff) - 1)])
                retries += 1
                self.retries += 1
                continue
            if response.status_code == httpx.codes.NOT_FOUND:
                return None
            if response.status_code != httpx.codes.OK:
                raise InvalidResponseError(f"HTTP {response.status_code}")
            try:
                return json.loads(response.content)
            except ValueError as error:
                raise InvalidResponseError("the answer is not JSON") from error


__all__ = [
    "BACKOFF_SECONDS",
    "BASE_URL",
    "DEFAULT_RETRY_AFTER",
    "HOST",
    "MAX_RATE_LIMIT_WAITS",
    "MAX_RETRY_AFTER_SECONDS",
    "RETRIES",
    "InvalidResponseError",
    "RansomwareLiveClient",
    "RansomwareLiveError",
    "SourceUnavailableError",
    "retry_after_seconds",
]
