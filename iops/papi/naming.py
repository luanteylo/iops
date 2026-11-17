"""Metric-name helpers for the PAPI probe."""

import re
from typing import Optional


INSTANT_SUFFIX = "=instant"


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
