"""Metric-name helpers for the PAPI probe."""

import re


def sanitize_name(name: str) -> str:
    """Lowercase ``name`` and replace every char other than a-z, 0-9, _ with ``_``."""
    return re.sub(r"[^a-z0-9_]", "_", name.lower())


def sanitize_event(event: str) -> str:
    """Drop a leading ``PAPI_`` (case-insensitive), then sanitize."""
    if event[:5].upper() == "PAPI_":
        event = event[5:]
    return sanitize_name(event)


def metric_name(region: str, event: str) -> str:
    """IOPS metric name for ``event`` measured in ``region``."""
    return f"papi_{sanitize_name(region)}_{sanitize_event(event)}"
