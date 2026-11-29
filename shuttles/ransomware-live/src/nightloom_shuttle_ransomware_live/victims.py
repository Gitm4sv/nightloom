"""Reading a ransomware.live victim record into what the Shuttle keeps.

ransomware.live describes a leak-site claim as (API v2, shortened)::

    {"victim": "Example Corp", "group": "examplegroup", "domain": "www.example.com",
     "attackdate": "2026-11-23T00:00:00+00:00",
     "discovered": "2026-11-23T23:22:35.483911+00:00",
     "country": "US", "activity": "Manufacturing", "press": null,
     "url": "https://www.ransomware.live/id/...",
     "claim_url": "http://<group>.onion/...", "screenshot": "https://images...png",
     "description": "...", "data_size": null, "ransom": null, "infostealer": {...}}

Kept: the victim's name (as the claim's title), the group, the victim's site
(its registrable domain, only to match the claim to the input), the attack and
discovery dates, the country, the sector (``activity``), whether press reports
are linked, and the claim's page on ransomware.live.

Never kept: the description (the group's or the tracker's own prose, which can
name people), the ``claim_url`` (the group's .onion leak page), the screenshot,
ransom and data-size figures, and the ``infostealer`` counts. A record without a
usable victim name or group is :class:`InvalidVictimError`; an optional field
in an unexpected form, or a placeholder such as ``N/A``, is left out.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

from nightloom_core.entities import EntityType
from nightloom_core.normalize import (
    NormalizationError,
    normalize,
    normalize_text,
    registrable_domain,
)

MAX_TEXT_LENGTH = 200
# The victim's part of a Breach's value, so "Ransomware claim: <victim> (<group>)" fits.
MAX_VICTIM_LENGTH = 120
REFERENCE_PREFIX = "https://www.ransomware.live/"
PLACEHOLDERS = frozenset({"", "n/a", "na", "none", "null", "unknown", "not found", "-"})
VALUE_TEMPLATE = "Ransomware claim: {victim} ({group})"


class InvalidVictimError(ValueError):
    """A record is not a usable ransomware.live claim (no usable victim or group)."""


@dataclass(frozen=True)
class VictimClaim:
    """The parts of a ransomware.live victim record the Shuttle keeps."""

    victim: str
    group: str
    site: str | None = None
    attack_date: date | None = None
    discovered_at: datetime | None = None
    country: str | None = None
    sector: str | None = None
    press_coverage: bool = False
    reference_url: str | None = None

    @property
    def value(self) -> str:
        """The Breach's value: stable for one group's claim against one victim."""
        victim = self.victim
        if len(victim) > MAX_VICTIM_LENGTH:
            victim = victim[: MAX_VICTIM_LENGTH - 3].rstrip() + "..."
        return VALUE_TEMPLATE.format(victim=victim, group=self.group)

    def properties(self) -> dict[str, Any]:
        """The claim as Breach properties (only those present)."""
        values: dict[str, Any] = {
            "title": self.victim,
            "threat_actor": self.group,
            "breach_date": self.attack_date,
            "added_at": self.discovered_at,
            "country": self.country,
            "sector": self.sector,
            "press_coverage": self.press_coverage,
            "reference_url": self.reference_url,
        }
        return {key: value for key, value in values.items() if value is not None}


def _text(value: Any) -> str | None:
    if not isinstance(value, str) or value.strip().casefold() in PLACEHOLDERS:
        return None
    try:
        text = normalize_text(value)
    except NormalizationError:
        return None
    return text if len(text) <= MAX_TEXT_LENGTH else None


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace(" ", "T", 1))
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _date(value: Any) -> date | None:
    moment = _datetime(value)
    return None if moment is None else moment.date()


def _country(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    return code if len(code) == 2 and code.isascii() and code.isalpha() else None


def site_of(value: Any) -> str | None:
    """The registrable domain of a record's ``domain`` field (a name or a URL)."""
    if not isinstance(value, str) or value.strip().casefold() in PLACEHOLDERS:
        return None
    text = value.strip()
    try:
        host = urlsplit(text if "://" in text else f"//{text}").hostname
    except ValueError:
        return None
    if not host:
        return None
    try:
        name = normalize(EntityType.DOMAIN, host).value
    except NormalizationError:
        return None
    return registrable_domain(name)


def _reference(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url.startswith(REFERENCE_PREFIX) or len(url) > 2048 or any(c.isspace() for c in url):
        return None
    return url


def _press(value: Any) -> bool:
    if isinstance(value, list | dict):
        return len(value) > 0
    return isinstance(value, str) and value.strip().casefold() not in PLACEHOLDERS


def parse_victim(item: Any) -> VictimClaim:
    """The :class:`VictimClaim` of one item of a ransomware.live victim list."""
    if not isinstance(item, dict):
        raise InvalidVictimError("the record is not an object")
    victim = _text(item.get("victim"))
    group = _text(item.get("group"))
    if victim is None or group is None:
        raise InvalidVictimError("the record has no usable victim or group")
    return VictimClaim(
        victim=victim,
        group=group,
        site=site_of(item.get("domain")),
        attack_date=_date(item.get("attackdate")),
        discovered_at=_datetime(item.get("discovered")),
        country=_country(item.get("country")),
        sector=_text(item.get("activity")),
        press_coverage=_press(item.get("press")),
        reference_url=_reference(item.get("url")),
    )


__all__ = [
    "MAX_VICTIM_LENGTH",
    "InvalidVictimError",
    "VictimClaim",
    "parse_victim",
    "site_of",
]
