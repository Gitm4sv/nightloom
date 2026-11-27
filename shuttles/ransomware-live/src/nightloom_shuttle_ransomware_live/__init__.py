"""Nightloom Shuttle: ransomware leak-site claims against a site, from ransomware.live.

See :mod:`nightloom_shuttle_ransomware_live.shuttle` for what it finds,
:mod:`nightloom_shuttle_ransomware_live.client` for how it talks to the API and
:mod:`nightloom_shuttle_ransomware_live.victims` for what it reads from a claim.
"""

from nightloom_shuttle_ransomware_live.shuttle import RansomwareLiveShuttle

__all__ = ["RansomwareLiveShuttle"]
