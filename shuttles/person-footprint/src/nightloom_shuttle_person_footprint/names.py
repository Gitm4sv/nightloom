"""A person's name: whether it can be searched, and what counts as a match.

A name search finds namesakes; the rules here are loose, and every result is
a lead to review:

- a name is **usable** with one word or more (three characters in all): a
  full name, a single name or a handle such as ``alex_example99``;
- a profile **has the name** when its display name carries the name's words
  next to each other, or starts with the first and ends with the last (case,
  punctuation and emoji aside): ``Alex Q. Example`` and ``Dr Alex Example``
  are both ``Alex Example``;
- a text **mentions** the name when the name's words appear in it next to
  each other, in order.

Only letters, digits, underscores, spaces and ``. ' -`` are allowed in a
name, so it can be quoted as a phrase in a search without carrying a search
operator: this keeps the query well-formed, it does not narrow what is found.
"""

import re

MIN_WORDS = 1
MIN_LETTERS = 3
MAX_LENGTH = 100
# Words of letters (any script), digits or underscores, separated by spaces, dots,
# apostrophes or hyphens.
_NAME = re.compile(r"\w+(?:[ .'\u2019-]+\w+)*\.?")
_WORDS = re.compile(r"\w+")


def name_words(text: str) -> tuple[str, ...]:
    """The words of ``text``, case-folded; punctuation and emoji left out."""
    return tuple(_WORDS.findall(text.casefold()))


def is_usable(name: str) -> bool:
    """Whether ``name`` is plain enough to search for as a quoted phrase."""
    text = " ".join(name.split())
    if len(text) > MAX_LENGTH or not _NAME.fullmatch(text):
        return False
    words = name_words(text)
    return len(words) >= MIN_WORDS and sum(len(word) for word in words) >= MIN_LETTERS


def phrase(name: str) -> str:
    """``name`` as a quoted search phrase (only for names that are usable)."""
    return '"' + " ".join(name.split()) + '"'


def same_name(display_name: str, name: str) -> bool:
    """Whether a profile's display name carries the name (middle names and titles allowed)."""
    wanted, words = name_words(name), name_words(display_name)
    if not wanted or not words:
        return False
    around = len(wanted) > 1 and words[0] == wanted[0] and words[-1] == wanted[-1]
    return around or mentions_name(display_name, name)


def mentions_name(text: str, name: str) -> bool:
    """Whether ``text`` has the name's words next to each other, in order."""
    wanted = name_words(name)
    words = name_words(text)
    size = len(wanted)
    return size > 0 and any(
        words[start : start + size] == wanted for start in range(len(words) - size + 1)
    )


__all__ = [
    "MIN_LETTERS",
    "MIN_WORDS",
    "is_usable",
    "mentions_name",
    "name_words",
    "phrase",
    "same_name",
]
