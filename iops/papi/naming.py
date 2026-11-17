"""Metric-name helpers for the PAPI probe."""

import re
from typing import Optional


INSTANT_SUFFIX = "=instant"
KOKKOS_REGION_PREFIX = "kokkosp_profile_region:"


def kokkos_region_name(name: str) -> str:
    """Region ``name`` without the official Kokkos Tools connector's prefix.

    The connector writes a Kokkos profile region ``TimeLoop`` as
    ``kokkosp_profile_region:TimeLoop``; the region-only connector and PAPI
    markers in the code write ``TimeLoop``. Removing the prefix gives both the
    same region and metric names. Kernels (``kokkosp_parallel_for:...``), deep
    copies and profile sections keep the name the connector gave them.
    """
    if name.startswith(KOKKOS_REGION_PREFIX) and len(name) > len(KOKKOS_REGION_PREFIX):
        return name[len(KOKKOS_REGION_PREFIX):]
    return name


def event_key(event: str) -> str:
    """``event`` without PAPI high-level's ``=instant`` qualifier.

    Only that suffix is removed: native events can carry other ``=`` qualifiers
    (``perf::X:c=1``) that are part of the event's identity.
    """
    return event[: -len(INSTANT_SUFFIX)] if event.endswith(INSTANT_SUFFIX) else event


def sanitize_name(name: str) -> str:
    """Lowercase ``name`` and replace every char other than a-z, 0-9, _ with ``_``."""
    return re.sub(r"[^a-z0-9_]", "_", name.lower())


def sanitize_event(event: str) -> str:
    """Drop a leading ``PAPI_`` (case-insensitive), then sanitize."""
    if event[:5].upper() == "PAPI_":
        event = event[5:]
    return sanitize_name(event)


def metric_name(region: str, event: str, short: Optional[str] = None) -> str:
    """IOPS metric name for ``event`` measured in ``region``.

    ``short`` (a user-given short event name) replaces the part derived from ``event``.
    """
    return f"papi_{sanitize_name(region)}_{short or sanitize_event(event)}"
