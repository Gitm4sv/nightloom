"""Nightloom Shuttle: accounts that may impersonate an organization's brand or executives.

See :mod:`nightloom_shuttle_impersonation.shuttle` for what it looks for,
:mod:`nightloom_shuttle_impersonation.names` for how names are matched and
:mod:`nightloom_shuttle_impersonation.config` for the operator's watch list.
"""

from nightloom_shuttle_impersonation.shuttle import ImpersonationWatchShuttle

__all__ = ["ImpersonationWatchShuttle"]
