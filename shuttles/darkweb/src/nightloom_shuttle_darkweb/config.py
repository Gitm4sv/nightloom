"""The dark web Shuttle's settings: the Tor proxy and the sources it asks.

``NIGHTLOOM_TOR_PROXY``
    Where Tor's SOCKS port is, as ``socks5://<host>:<port>``. The default,
    ``socks5://tor:9050``, is the optional ``tor`` Compose service
    (``make up DARKWEB=1``).

``NIGHTLOOM_DARKWEB_AHMIA``
    ``false`` turns off the one built-in source, the Ahmia search engine
    (asked on its own .onion address). On by default.

``NIGHTLOOM_DARKWEB_SOURCES``
    The operator's own sources, as one line of JSON: a list of at most
    :data:`MAX_SOURCES` objects::

        [{"name": "Example Forum",
          "kind": "forum",
          "search_url": "http://<56 characters>.onion/search.php?keywords={query}",
          "cookie": "session=...",
          "result_pattern": "showthread\\\\.php\\\\?tid=[0-9]+"}]

    ``name``
        What findings and notes call the source (1 to 40 characters).
    ``kind``
        ``search`` for a search engine (its results are pages on other onion
        sites) or ``forum`` for a site searched for its own pages.
    ``search_url``
        The address of the source's search, on a v3 .onion host, with
        ``{query}`` once where the search term goes.
    ``cookie`` (optional)
        The ``Cookie`` header of a session **you** opened there, signed in
        with an account you hold (copy it from Tor Browser). The Shuttle
        never signs in itself and never solves a CAPTCHA; when the session
        ends, a note asks for a new one. It is sent to that one host only.
    ``result_pattern`` (optional)
        A regular expression a result's address must match. With it, every
        matching link on the answer is a result (the source's own search is
        trusted); without it, only links whose text shows the search term.
    ``user_agent`` (optional)
        The ``User-Agent`` to send to this source instead of Nightloom's,
        for sites that tie a session to the browser that opened it.

Every value is read from the worker's environment, never stored with a case,
logged or shown, and never quoted in an error: a cookie is a credential.
"""

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from nightloom_sdk import ShuttleConfigurationError

TOR_VARIABLE = "NIGHTLOOM_TOR_PROXY"
SOURCES_VARIABLE = "NIGHTLOOM_DARKWEB_SOURCES"
AHMIA_VARIABLE = "NIGHTLOOM_DARKWEB_AHMIA"
DEFAULT_TOR_PROXY = "socks5://tor:9050"

MAX_SOURCES = 20
MAX_NAME_LENGTH = 40
MAX_URL_LENGTH = 2048
MAX_COOKIE_LENGTH = 4096
MAX_PATTERN_LENGTH = 200
MAX_USER_AGENT_LENGTH = 300
QUERY_MARK = "{query}"
SEARCH = "search"
FORUM = "forum"
KINDS = frozenset({SEARCH, FORUM})
SOURCE_FIELDS = frozenset({"name", "kind", "search_url", "cookie", "result_pattern", "user_agent"})

# A v3 onion service: 56 base32 characters, with optional subdomains.
_ONION_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){0,4}[a-z2-7]{56}\.onion")
_PROXY = re.compile(
    r"socks5h?://(?P<host>[A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:]{2,45}\]):(?P<port>[0-9]{1,5})/?"
)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")

AHMIA_HOST = "juhanurmihxlp77nkq76byazcldy2hlmovfu2epvl5ankdibsot4csyd.onion"
AHMIA_NAME = "Ahmia"


def is_onion_host(host: str) -> bool:
    """Whether ``host`` is a v3 .onion name (or a subdomain of one)."""
    return len(host) <= 253 and _ONION_HOST.fullmatch(host.lower()) is not None


@dataclass(frozen=True)
class TorProxy:
    """Tor's SOCKS5 port."""

    host: str
    port: int


@dataclass(frozen=True)
class Source:
    """One place the Shuttle searches. See the module docstring."""

    name: str
    kind: str
    search_url: str
    cookie: str | None = field(default=None, repr=False)
    result_pattern: re.Pattern[str] | None = None
    user_agent: str | None = None
    # Built-in sources only: a page whose search form's hidden fields go with the search.
    form_url: str | None = None

    @property
    def host(self) -> str:
        return (urlsplit(self.search_url).hostname or "").lower()

    @property
    def signed_in(self) -> bool:
        return self.cookie is not None


AHMIA = Source(
    name=AHMIA_NAME,
    kind=SEARCH,
    search_url=f"http://{AHMIA_HOST}/search/?q={QUERY_MARK}",
    form_url=f"http://{AHMIA_HOST}/",
)


def load_tor_proxy() -> TorProxy:
    """The Tor SOCKS5 proxy of ``NIGHTLOOM_TOR_PROXY`` (default: the ``tor`` service)."""
    value = os.environ.get(TOR_VARIABLE, "").strip() or DEFAULT_TOR_PROXY
    match = _PROXY.fullmatch(value)
    if match is None or not 0 < int(match.group("port")) < 65536:
        raise ShuttleConfigurationError(
            f"{TOR_VARIABLE} must be a SOCKS5 address, such as {DEFAULT_TOR_PROXY}."
        )
    return TorProxy(host=match.group("host").strip("[]"), port=int(match.group("port")))


def load_ahmia_enabled() -> bool:
    """Whether the built-in Ahmia source is asked (``NIGHTLOOM_DARKWEB_AHMIA``, default yes)."""
    value = os.environ.get(AHMIA_VARIABLE, "").strip().lower()
    if value in {"", "true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise ShuttleConfigurationError(f"{AHMIA_VARIABLE} must be true or false.")


def _invalid(detail: str) -> ShuttleConfigurationError:
    return ShuttleConfigurationError(
        f"{SOURCES_VARIABLE} is not a valid list of sources: {detail}."
    )


def _header_value(value: Any, what: str, limit: int) -> str | None:
    """An optional HTTP header value: printable ASCII on one line."""
    if value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise _invalid(f"{what} must be text of 1 to {limit} characters")
    text = value.strip()
    if not text.isascii() or not text.isprintable():
        raise _invalid(f"{what} must be printable ASCII on one line")
    return text


def _search_url(value: Any) -> str:
    problem = "search_url must be an http(s) address on a v3 .onion host with {query} once"
    if not isinstance(value, str) or not 0 < len(value) <= MAX_URL_LENGTH:
        raise _invalid(problem)
    if value.count(QUERY_MARK) != 1 or not value.isascii() or not value.isprintable():
        raise _invalid(problem)
    if any(character.isspace() for character in value):
        raise _invalid(problem)
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        _ = parts.port
    except ValueError:
        raise _invalid(problem) from None
    if parts.scheme not in {"http", "https"} or "@" in parts.netloc or not is_onion_host(host):
        raise _invalid(problem)
    if QUERY_MARK not in parts.path and QUERY_MARK not in parts.query:
        raise _invalid(problem)
    return value


def _pattern(value: Any) -> re.Pattern[str] | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value) <= MAX_PATTERN_LENGTH:
        raise _invalid(f"result_pattern must be text of 1 to {MAX_PATTERN_LENGTH} characters")
    try:
        return re.compile(value)
    except re.error:
        raise _invalid("result_pattern is not a regular expression") from None


def _source(value: Any) -> Source:
    if not isinstance(value, dict) or not set(value) <= SOURCE_FIELDS:
        raise _invalid(f"a source is an object with {', '.join(sorted(SOURCE_FIELDS))} only")
    name = value.get("name")
    if not isinstance(name, str) or _NAME.fullmatch(" ".join(name.split())) is None:
        raise _invalid(
            f"name must be 1 to {MAX_NAME_LENGTH} letters, digits, spaces and . _ - "
            "(starting with a letter or digit)"
        )
    kind = value.get("kind")
    if kind not in KINDS:
        raise _invalid("kind must be search or forum")
    return Source(
        name=" ".join(name.split()),
        kind=kind,
        search_url=_search_url(value.get("search_url")),
        cookie=_header_value(value.get("cookie"), "cookie", MAX_COOKIE_LENGTH),
        result_pattern=_pattern(value.get("result_pattern")),
        user_agent=_header_value(value.get("user_agent"), "user_agent", MAX_USER_AGENT_LENGTH),
    )


def load_sources() -> tuple[Source, ...]:
    """The operator's sources of ``NIGHTLOOM_DARKWEB_SOURCES``; empty if none is set."""
    text = os.environ.get(SOURCES_VARIABLE, "").strip()
    if not text:
        return ()
    try:
        body = json.loads(text)
    except ValueError:
        raise _invalid("it is not JSON") from None
    if not isinstance(body, list) or len(body) > MAX_SOURCES:
        raise _invalid(f"it must be a list of at most {MAX_SOURCES} sources")
    sources = tuple(_source(item) for item in body)
    names = [source.name.casefold() for source in sources]
    if len(set(names)) != len(names) or AHMIA_NAME.casefold() in names:
        raise _invalid(f"every source needs its own name, and {AHMIA_NAME} is built in")
    return sources


def configured_sources() -> tuple[Source, ...]:
    """Every source to ask: Ahmia unless turned off, then the operator's own."""
    builtin = (AHMIA,) if load_ahmia_enabled() else ()
    return builtin + load_sources()


__all__ = [
    "AHMIA",
    "AHMIA_HOST",
    "AHMIA_NAME",
    "AHMIA_VARIABLE",
    "DEFAULT_TOR_PROXY",
    "FORUM",
    "MAX_SOURCES",
    "QUERY_MARK",
    "SEARCH",
    "SOURCES_VARIABLE",
    "TOR_VARIABLE",
    "Source",
    "TorProxy",
    "configured_sources",
    "is_onion_host",
    "load_ahmia_enabled",
    "load_sources",
    "load_tor_proxy",
]
