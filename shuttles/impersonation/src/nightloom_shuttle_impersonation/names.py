"""Brand names, the handles derived from them, and matching a profile to a name.

A **brand term** is a name squeezed to lower-case letters and digits
(``Florida Blue, Inc.`` becomes ``floridablue``), with legal suffixes left
out. Terms shorter than :data:`MIN_TERM_LENGTH` are dropped: a three-letter
term matches thousands of unrelated accounts.

A handle **contains** a term when its own squeezed form does
(``FloridaBlue-HR`` contains ``floridablue``). An **exact** handle is one of
:func:`handle_variants`: the term itself or the term with a suffix an
impersonator likes (``official``, ``careers``, ``hr``, ``dev``).
"""

import re

from nightloom_shuttle_impersonation.config import Watch

MIN_TERM_LENGTH = 4
LEGAL_SUFFIXES = frozenset(
    {"co", "company", "corp", "corporation", "group", "holding", "holdings", "inc",
     "incorporated", "limited", "llc", "lp", "ltd", "plc"}
)  # fmt: skip
VARIANT_SUFFIXES = ("", "official", "careers", "hr", "dev")
_WORDS = re.compile(r"[a-z0-9]+")


def squeeze(text: str) -> str:
    """``text`` as lower-case letters and digits only."""
    return "".join(_WORDS.findall(text.casefold()))


def brand_term(name: str) -> str | None:
    """The brand term of a name, legal suffixes left out; ``None`` if too short."""
    words = [word for word in _WORDS.findall(name.casefold()) if word not in LEGAL_SUFFIXES]
    term = "".join(words)
    return term if len(term) >= MIN_TERM_LENGTH else None


def brand_terms(organization: str, watch: Watch) -> tuple[str, ...]:
    """The organization's own term, then the watch list's brands, without repeats."""
    terms = [brand_term(organization), *(brand_term(brand) for brand in watch.brands)]
    return tuple(dict.fromkeys(term for term in terms if term is not None))


def handle_variants(term: str) -> tuple[str, ...]:
    """The exact handles checked on each platform for ``term``."""
    return tuple(f"{term}{suffix}" for suffix in VARIANT_SUFFIXES)


def contains_term(handle: str, terms: tuple[str, ...]) -> str | None:
    """The first term ``handle`` contains, or ``None``."""
    squeezed = squeeze(handle)
    return next((term for term in terms if term in squeezed), None)


def same_person_name(display_name: str, executive: str) -> bool:
    """Whether a profile's display name is the executive's name (case and punctuation aside)."""
    return _WORDS.findall(display_name.casefold()) == _WORDS.findall(executive.casefold())


def names_brand(texts: list[str], terms: tuple[str, ...], organization: str) -> bool:
    """Whether any text names the brand: a term, or the organization's name as words."""
    words = " ".join(_WORDS.findall(organization.casefold()))
    for text in texts:
        if contains_term(text, terms) is not None:
            return True
        if words and words in " ".join(_WORDS.findall(text.casefold())):
            return True
    return False


__all__ = [
    "MIN_TERM_LENGTH",
    "brand_term",
    "brand_terms",
    "contains_term",
    "handle_variants",
    "names_brand",
    "same_person_name",
    "squeeze",
]
