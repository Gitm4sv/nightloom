"""The operator's watch list: ``NIGHTLOOM_IMPERSONATION_WATCH``.

Without it the Shuttle still works: it derives one brand name from the
Organization's own name. The watch list adds, per organization, more brand
names, the executives whose names to watch, and the accounts the
organization owns (so they are never reported as impersonations). It is one
JSON object, keyed by the Organization's name as the case stores it::

    {"Florida Blue": {
        "brands": ["floridablue", "bcbsfl"],
        "executives": ["Jane Example", "Sam Sample"],
        "owned": ["github:floridablue", "dockerhub:floridablue"]}}

``owned`` entries are ``<platform>:<handle>``, with the platform written as
in :data:`PLATFORM_KEYS`. The value is read from the worker's environment,
never stored with a case and never quoted in an error: executive names stay
with the operator.
"""

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from nightloom_sdk import ShuttleConfigurationError

WATCH_VARIABLE = "NIGHTLOOM_IMPERSONATION_WATCH"
MAX_ORGANIZATIONS = 50
MAX_BRANDS = 10
MAX_EXECUTIVES = 10
MAX_OWNED = 100
MAX_NAME_LENGTH = 100
PLATFORM_KEYS = frozenset({"github", "gitlab", "dockerhub", "npm", "pypi", "codeberg"})
OWNED = re.compile(r"^([a-z]+):([A-Za-z0-9][A-Za-z0-9._-]{0,99})$")


@dataclass(frozen=True)
class Watch:
    """What to watch for one organization."""

    brands: tuple[str, ...] = ()
    executives: tuple[str, ...] = ()
    owned: frozenset[str] = field(default_factory=frozenset)


def _invalid(detail: str) -> ShuttleConfigurationError:
    return ShuttleConfigurationError(f"{WATCH_VARIABLE} is not a valid watch list: {detail}.")


def _strings(value: Any, what: str, limit: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > limit:
        raise _invalid(f"{what} must be a list of at most {limit} names")
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not 0 < len(item.strip()) <= MAX_NAME_LENGTH:
            raise _invalid(f"every item of {what} must be a name of 1 to {MAX_NAME_LENGTH} chars")
        names.append(" ".join(item.split()))
    return tuple(dict.fromkeys(names))


def _watch(value: Any) -> Watch:
    if not isinstance(value, dict) or not set(value) <= {"brands", "executives", "owned"}:
        raise _invalid("each organization maps to brands, executives and owned only")
    executives = _strings(value.get("executives"), "executives", MAX_EXECUTIVES)
    if any(len(name.split()) < 2 for name in executives):
        raise _invalid("an executive needs a first and a last name")
    owned: set[str] = set()
    for item in _strings(value.get("owned"), "owned", MAX_OWNED):
        match = OWNED.fullmatch(item.lower())
        if match is None or match.group(1) not in PLATFORM_KEYS:
            raise _invalid("owned entries are <platform>:<handle>, platforms as documented")
        owned.add(item.lower())
    return Watch(
        brands=_strings(value.get("brands"), "brands", MAX_BRANDS),
        executives=executives,
        owned=frozenset(owned),
    )


def load_watch_list() -> dict[str, Watch]:
    """The watch list by organization name (case-folded); empty if none is set."""
    text = os.environ.get(WATCH_VARIABLE, "").strip()
    if not text:
        return {}
    try:
        body = json.loads(text)
    except ValueError:
        raise _invalid("it is not JSON") from None
    if not isinstance(body, dict) or len(body) > MAX_ORGANIZATIONS:
        raise _invalid(f"it must be an object of at most {MAX_ORGANIZATIONS} organizations")
    watches: dict[str, Watch] = {}
    for name, value in body.items():
        if not isinstance(name, str) or not name.strip():
            raise _invalid("organization names must be text")
        watches[" ".join(name.split()).casefold()] = _watch(value)
    return watches


__all__ = ["PLATFORM_KEYS", "WATCH_VARIABLE", "Watch", "load_watch_list"]
