"""The operator's optional credentials for the sources that need them.

``NIGHTLOOM_COURTLISTENER_TOKEN``
    An API token of a free CourtListener account
    (https://www.courtlistener.com/help/api/rest/#permissions): 40
    hexadecimal characters. Without it, court records are not searched.

``NIGHTLOOM_REDDIT_CLIENT_ID`` and ``NIGHTLOOM_REDDIT_CLIENT_SECRET``
    The credentials of a Reddit app the operator registered
    (https://www.reddit.com/prefs/apps, type *script* or *web app*), used for
    Reddit's application-only OAuth. Reddit's Data API is not open to
    unregistered clients; without both, Reddit is not searched.

They are read from the worker's environment, never stored with a case,
logged or shown. An empty or unset variable means "not configured".
"""

import os
import re
from dataclasses import dataclass

from nightloom_sdk import ShuttleConfigurationError

COURTLISTENER_VARIABLE = "NIGHTLOOM_COURTLISTENER_TOKEN"
REDDIT_ID_VARIABLE = "NIGHTLOOM_REDDIT_CLIENT_ID"
REDDIT_SECRET_VARIABLE = "NIGHTLOOM_REDDIT_CLIENT_SECRET"  # noqa: S105 (a variable name)
COURTLISTENER_PATTERN = re.compile(r"^[0-9a-f]{40}$")
REDDIT_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,100}$")


@dataclass(frozen=True)
class RedditCredentials:
    client_id: str
    client_secret: str

    def __repr__(self) -> str:  # never print the secret
        return "RedditCredentials(...)"


def load_courtlistener_token() -> str | None:
    """The configured token, ``None`` if there is none; a malformed one is an error."""
    value = os.environ.get(COURTLISTENER_VARIABLE, "").strip()
    if not value:
        return None
    if not COURTLISTENER_PATTERN.fullmatch(value):
        raise ShuttleConfigurationError(
            f"{COURTLISTENER_VARIABLE} must be a CourtListener API token: "
            "40 lower-case hexadecimal characters."
        )
    return value


def load_reddit_credentials() -> RedditCredentials | None:
    """The configured Reddit app, ``None`` if there is none; half of one is an error."""
    client_id = os.environ.get(REDDIT_ID_VARIABLE, "").strip()
    secret = os.environ.get(REDDIT_SECRET_VARIABLE, "").strip()
    if not client_id and not secret:
        return None
    if not client_id or not secret:
        raise ShuttleConfigurationError(
            f"Set both {REDDIT_ID_VARIABLE} and {REDDIT_SECRET_VARIABLE}, or neither."
        )
    if not REDDIT_PATTERN.fullmatch(client_id) or not REDDIT_PATTERN.fullmatch(secret):
        raise ShuttleConfigurationError(
            f"{REDDIT_ID_VARIABLE} and {REDDIT_SECRET_VARIABLE} must be a Reddit app's "
            "client ID and secret (letters, digits, '-' and '_')."
        )
    return RedditCredentials(client_id=client_id, client_secret=secret)


__all__ = [
    "COURTLISTENER_VARIABLE",
    "REDDIT_ID_VARIABLE",
    "REDDIT_SECRET_VARIABLE",
    "RedditCredentials",
    "load_courtlistener_token",
    "load_reddit_credentials",
]
