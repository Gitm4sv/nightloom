"""Reading a source's answer: which links on a results page are mentions of the term.

A results page is HTML the Shuttle does not control, from sites nobody
vouches for. It is parsed with the standard library's tolerant parser, never
rendered or run, and only this is read from it:

- every link (:func:`links`): its address, its own text and the text of the
  block around it (the list item, table row or box of one result);
- for built-in sources, the hidden fields of the search form
  (:func:`form_fields`).

:func:`extract_mentions` then keeps the links that are results:

- the address must be an http(s) address on a v3 .onion host; a search
  engine's redirect link (``...?url=http://<onion>/...``) counts as the page
  it leads to. A ``search`` source's results are on other hosts, a ``forum``
  source's on its own, and links back to the search itself are skipped;
- with the source's ``result_pattern``, every link whose address matches is
  a result; without it, only links whose own text shows the term
  (:func:`term_pattern`: the whole name, not part of a longer one), and the
  first link of a block whose text shows it (a result's box names the page
  first; the poster's profile and other links in it are not results).

**What is kept** of a result is its title and its address, both cleaned:

- :func:`clean_title` shortens the link's text and replaces every email
  address in it, and a password or hash glued to one (``a@b.example:secret``),
  with ``[email]``: titles of leak posts carry them, and Nightloom keeps
  neither people's addresses nor leaked credentials;
- :func:`clean_url` drops the fragment and every query parameter that looks
  like a session or carries the search term.

The surrounding text is used to match and then discarded. The page a result
leads to is never opened.
"""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote_plus, unquote, urlencode, urljoin, urlsplit, urlunsplit

from nightloom_core.entities import EntityType
from nightloom_core.normalize import NormalizationError, normalize
from nightloom_shuttle_darkweb.config import FORUM, SEARCH, Source, is_onion_host

MAX_LINKS = 5000
MAX_MENTIONS_PER_SOURCE = 50
TITLE_MAX_LENGTH = 200
LINK_TEXT_LIMIT = 500
# A block with more text than this is a page section, not one result: no context.
CONTEXT_LIMIT = 1500
MAX_CLEAN_URL_LENGTH = 2000
EMAIL_MARK = "[email]"

_BLOCKS = frozenset({"li", "tr", "article", "div", "section", "dd"})
_SKIPPED = frozenset({"script", "style", "noscript", "template", "svg"})
_SESSION_PARAMETERS = frozenset(
    {
        "sid",
        "phpsessid",
        "session",
        "sessionid",
        "session_id",
        "token",
        "_xftoken",
        "csrf",
        "csrf_token",
        "auth",
        "highlight",
        "hilit",
    }
)
_LONG_HEX = re.compile(r"[0-9a-fA-F]{32,}")
_EMAIL = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}(?:\s?[:;|]\s?\S{1,200})?"
)
_EMBEDDED = re.compile(r"[?&][A-Za-z0-9_.-]{1,40}=(https?://\S+)$")
_EMBEDDED_ENCODED = re.compile(r"[?&][A-Za-z0-9_.-]{1,40}=(https?%3A%2F%2F[^&#\s]+)", re.IGNORECASE)


@dataclass(frozen=True)
class Link:
    """A link on a page: its address as written, its text and the text of its block."""

    href: str
    text: str
    context: str = ""
    # Whether it is the first link of its block: the one a result's box is about.
    first: bool = True


@dataclass(frozen=True)
class Mention:
    """A page, found at a source, that mentions the term."""

    title: str
    url: str
    source: str
    kind: str
    signed_in: bool = False


def _one_line(text: str) -> str:
    return " ".join("".join(ch for ch in text if ch.isprintable() or ch.isspace()).split())


class _Block:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.parts: list[str] = []
        self.size = 0
        self.anchors: list[tuple[str, str]] = []

    def add(self, data: str) -> None:
        if self.size <= CONTEXT_LIMIT:
            self.parts.append(data)
        self.size += len(data)

    @property
    def context(self) -> str:
        return "" if self.size > CONTEXT_LIMIT else _one_line(" ".join(self.parts))


class _LinkParser(HTMLParser):
    """Collects :class:`Link` objects; tolerant of unclosed and misnested tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[Link] = []
        self._blocks: list[_Block] = []
        self._skipping: list[str] = []
        self._href: str | None = None
        self._text: list[str] = []
        self._text_size = 0

    @property
    def _full(self) -> bool:
        return len(self.found) + sum(len(block.anchors) for block in self._blocks) >= MAX_LINKS

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED:
            self._skipping.append(tag)
        elif self._skipping:
            return
        elif tag in _BLOCKS:
            self._blocks.append(_Block(tag))
        elif tag == "a":
            self._end_anchor()
            href = dict(attrs).get("href")
            if href and not self._full:
                self._href, self._text, self._text_size = href, [], 0

    def handle_endtag(self, tag: str) -> None:
        if self._skipping:
            if tag == self._skipping[-1]:
                self._skipping.pop()
            return
        if tag == "a":
            self._end_anchor()
        elif tag in _BLOCKS and any(block.tag == tag for block in self._blocks):
            self._end_anchor()
            while self._blocks:
                block = self._blocks.pop()
                self._flush(block)
                if block.tag == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self._skipping:
            return
        if self._href is not None and self._text_size <= LINK_TEXT_LIMIT:
            self._text.append(data)
            self._text_size += len(data)
        for block in self._blocks:
            block.add(data)

    def _end_anchor(self) -> None:
        if self._href is None:
            return
        anchor = (self._href, _one_line(" ".join(self._text)))
        self._href = None
        if self._blocks:
            self._blocks[-1].anchors.append(anchor)
        else:
            self.found.append(Link(href=anchor[0], text=anchor[1]))

    def _flush(self, block: _Block) -> None:
        context = block.context
        self.found.extend(
            Link(href=href, text=text, context=context, first=position == 0)
            for position, (href, text) in enumerate(block.anchors)
        )

    def close(self) -> None:
        super().close()
        self._end_anchor()
        while self._blocks:
            self._flush(self._blocks.pop())


def links(page: str) -> list[Link]:
    """Every link of an HTML page (at most :data:`MAX_LINKS`), with its text and block."""
    parser = _LinkParser()
    parser.feed(page)
    parser.close()
    return parser.found


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, tuple[str, str]]] = []
        self._open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "form":
            self.forms.append({})
            self._open = True
        elif tag == "input" and self._open:
            fields = dict(attrs)
            name = fields.get("name")
            if name:
                kind = (fields.get("type") or "text").lower()
                self.forms[-1][name] = (kind, fields.get("value") or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._open = False


def form_fields(page: str, query_field: str) -> dict[str, str]:
    """The hidden fields of the form that has an input named ``query_field``.

    A search form may carry a hidden field that the site expects back with
    the search (as every browser sends it). Empty if there is no such form.
    """
    parser = _FormParser()
    parser.feed(page)
    parser.close()
    for form in parser.forms:
        if query_field in form:
            return {
                name: value
                for name, (kind, value) in form.items()
                if kind == "hidden" and name != query_field and len(name) + len(value) <= 200
            }
    return {}


def term_pattern(term: str) -> re.Pattern[str]:
    """Matches ``term`` in case-folded text as a whole name, not inside a longer one.

    ``example.com`` matches ``www.example.com`` and ``admin@example.com`` but
    neither ``notexample.com`` nor ``example.community``.
    """
    words = [re.escape(word) for word in term.casefold().split()]
    return re.compile(r"(?<![a-z0-9])" + r"\s+".join(words) + r"(?![a-z0-9])")


def search_url(source: Source, term: str, extra: dict[str, str] | None = None) -> str:
    """The address that searches ``source`` for ``term`` (plus a form's hidden fields)."""
    url = source.search_url.replace("{query}", quote_plus(term))
    if extra:
        url += ("&" if "?" in url else "?") + urlencode(extra)
    return url


def result_url(page_url: str, href: str) -> str | None:
    """The .onion address a link leads to, or ``None`` if it is not one.

    A redirect link that carries its destination as a parameter
    (``/redirect?url=http://<onion>/...``, encoded or not) is the destination.
    """
    href = href.strip()
    plain = _EMBEDDED.search(href)
    encoded = _EMBEDDED_ENCODED.search(href)
    for destination in (
        plain.group(1) if plain else None,
        unquote(encoded.group(1)) if encoded else None,
    ):
        embedded = _onion_url(destination) if destination else None
        if embedded is not None:
            return embedded
    try:
        return _onion_url(urljoin(page_url, href))
    except ValueError:
        return None


def _onion_url(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or "@" in parts.netloc or not is_onion_host(host):
        return None
    return url


def clean_url(url: str, matcher: re.Pattern[str]) -> str | None:
    """``url`` without its fragment, session parameters and parameters showing the term.

    ``None`` if what is left is not a URL Nightloom can store.
    """
    try:
        parts = urlsplit(url)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return None
    kept = [
        (name, value)
        for name, value in pairs
        if name.lower() not in _SESSION_PARAMETERS
        and _LONG_HEX.fullmatch(value) is None
        and matcher.search(value.casefold()) is None
    ]
    cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), ""))
    if len(cleaned) > MAX_CLEAN_URL_LENGTH:
        return None
    try:
        return normalize(EntityType.URL, cleaned).value
    except NormalizationError:
        return None


def clean_title(text: str) -> str | None:
    """A link's text as a title: one line, email addresses replaced, shortened."""
    title = _one_line(_EMAIL.sub(EMAIL_MARK, _one_line(text)))
    if not title:
        return None
    if len(title) > TITLE_MAX_LENGTH:
        title = title[: TITLE_MAX_LENGTH - 1].rstrip() + "…"
    return title


def extract_mentions(
    page_url: str, page: str, source: Source, term: str
) -> tuple[list[Mention], int]:
    """The mentions of ``term`` among the results on ``page``, and how many results show none.

    At most :data:`MAX_MENTIONS_PER_SOURCE`, in the page's order, one per address.
    """
    matcher = term_pattern(term)
    search_path = urlsplit(source.search_url).path
    mentions: dict[str, Mention] = {}
    elsewhere = 0
    for link in links(page):
        target = result_url(page_url, link.href)
        if target is None:
            continue
        parts = urlsplit(target)
        own = (parts.hostname or "").lower() == source.host
        if own != (source.kind == FORUM):
            continue
        if own and parts.path == search_path:
            continue
        if source.result_pattern is not None:
            if source.result_pattern.search(target) is None:
                continue
        elif not (
            matcher.search(link.text.casefold())
            or (link.first and matcher.search(link.context.casefold()))
        ):
            elsewhere += int(source.kind == SEARCH)
            continue
        title = clean_title(link.text)
        url = clean_url(target, matcher)
        if title is None or url is None or url in mentions:
            continue
        if len(mentions) < MAX_MENTIONS_PER_SOURCE:
            mentions[url] = Mention(
                title=title,
                url=url,
                source=source.name,
                kind=source.kind,
                signed_in=source.signed_in,
            )
    return list(mentions.values()), elsewhere


__all__ = [
    "CONTEXT_LIMIT",
    "EMAIL_MARK",
    "MAX_LINKS",
    "MAX_MENTIONS_PER_SOURCE",
    "TITLE_MAX_LENGTH",
    "Link",
    "Mention",
    "clean_title",
    "clean_url",
    "extract_mentions",
    "form_fields",
    "links",
    "result_url",
    "search_url",
    "term_pattern",
]
