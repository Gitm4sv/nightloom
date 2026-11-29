"""Nightloom Shuttle: the public footprint of a named person (leads, rated C4).

See :mod:`nightloom_shuttle_person_footprint.shuttle` for what it finds,
:mod:`nightloom_shuttle_person_footprint.sources` for the sources it asks,
:mod:`nightloom_shuttle_person_footprint.names` for how names are matched and
:mod:`nightloom_shuttle_person_footprint.config` for the operator's credentials.
"""

from nightloom_shuttle_person_footprint.shuttle import PersonFootprintShuttle

__all__ = ["PersonFootprintShuttle"]
