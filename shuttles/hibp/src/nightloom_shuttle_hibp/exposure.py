"""Turning HIBP's domain search into totals, without keeping a single address.

HIBP's ``breacheddomain`` answers one entry per breached address at the
domain: its local part (the text before ``@``) and the breaches it is in::

    {"alias1": ["Adobe"], "alias2": ["Adobe", "Gawker", "Stratfor"]}

:func:`summarize` reads that and keeps only counts:

- how many distinct addresses are in at least one breach, and how many
  addresses each breach holds;
- how many look like **role** mailboxes (``info``, ``hr``, ``noreply``...);
- the **shapes** of the other, person-like local parts
  (:func:`local_part_shape`): ``first.last``, ``f.last``, ``first_last``,
  ``first-last``, ``single word`` (``jsmith`` and ``john`` look alike) and
  ``with digits``. The most common one is the domain's likely email format.

The local parts themselves are read in memory and dropped: nothing in a
:class:`DomainExposure` can be turned back into an address.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

MAX_LOCAL_PART = 64
ROLE_MAILBOXES = frozenset(
    {
        "abuse", "accounting", "accounts", "admin", "administrator", "alerts", "billing",
        "careers", "compliance", "contact", "customerservice", "dev", "devops", "feedback",
        "finance", "help", "helpdesk", "hostmaster", "hr", "info", "it", "jobs", "legal",
        "mail", "mailer-daemon", "marketing", "media", "news", "newsletter", "no-reply",
        "noc", "noreply", "notifications", "office", "ops", "payroll", "postmaster",
        "press", "privacy", "procurement", "purchasing", "recruiting", "reply", "root",
        "sales", "security", "service", "servicedesk", "soc", "support", "sysadmin",
        "team", "test", "webmaster",
    }
)  # fmt: skip
SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("first.last", re.compile(r"[a-z]{2,}\.[a-z]{2,}")),
    ("f.last", re.compile(r"[a-z]\.[a-z]{2,}")),
    ("first.m.last", re.compile(r"[a-z]{2,}\.[a-z]\.[a-z]{2,}")),
    ("first_last", re.compile(r"[a-z]{2,}_[a-z]{2,}")),
    ("first-last", re.compile(r"[a-z]{2,}-[a-z]{2,}")),
    ("single word", re.compile(r"[a-z]{2,}")),
    ("with digits", re.compile(r"[a-z][a-z._-]*\d+[a-z0-9._-]*")),
)
OTHER = "other"
ROLE = "role"


def local_part_shape(local_part: str) -> str:
    """The shape of one local part: a :data:`SHAPES` name, ``role`` or ``other``."""
    text = local_part.strip().lower().split("+", 1)[0]
    if text in ROLE_MAILBOXES:
        return ROLE
    for name, pattern in SHAPES:
        if pattern.fullmatch(text):
            return name
    return OTHER


@dataclass
class DomainExposure:
    """What a domain search says, as counts only."""

    addresses: int = 0
    role_addresses: int = 0
    malformed: int = 0
    per_breach: Counter[str] = field(default_factory=Counter)
    shapes: Counter[str] = field(default_factory=Counter)

    @property
    def email_format(self) -> tuple[str, float] | None:
        """The most common person-like shape and its share of them; ``None`` if none."""
        people = sum(count for shape, count in self.shapes.items() if shape != OTHER)
        if people == 0:
            return None
        shape, count = max(
            ((shape, count) for shape, count in self.shapes.items() if shape != OTHER),
            key=lambda item: (item[1], item[0]),
        )
        return shape, round(count / people, 3)


def summarize(body: dict[str, Any]) -> DomainExposure:
    """The counts of a ``breacheddomain`` answer. See the module docstring."""
    exposure = DomainExposure()
    for local_part, breaches in body.items():
        if (
            not isinstance(local_part, str)
            or not 0 < len(local_part) <= MAX_LOCAL_PART
            or not isinstance(breaches, list)
        ):
            exposure.malformed += 1
            continue
        names = {name.strip() for name in breaches if isinstance(name, str) and name.strip()}
        if not names:
            exposure.malformed += 1
            continue
        exposure.addresses += 1
        exposure.per_breach.update(names)
        shape = local_part_shape(local_part)
        if shape == ROLE:
            exposure.role_addresses += 1
        else:
            exposure.shapes[shape] += 1
    return exposure


__all__ = ["ROLE_MAILBOXES", "SHAPES", "DomainExposure", "local_part_shape", "summarize"]
