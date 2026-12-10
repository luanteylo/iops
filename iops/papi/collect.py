"""Per-test collection of PAPI metrics into execution metadata."""

from __future__ import annotations

import csv
from typing import TYPE_CHECKING, Optional

from iops.config.models import papi_active
from iops.papi.env import PAPI_DIRNAME
from iops.papi.naming import INSTANT_SUFFIX, event_key, sanitize_name
from iops.papi.reader import COUNTS_CSV, RANKS_REPORTED_METRIC, collect_papi, rank_value

if TYPE_CHECKING:
    from iops.config.models import ProbesConfig


def _write_counts_csv(path, collection) -> None:
    """Write per-rank values (long format, raw names), one row at a time.

    Counter events are summed over the region's instances; instantaneous events
    are their per-rank mean (see ``rank_value``).
    """
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["rank", "region", "event", "value"])
        for rd in collection.ranks:
            for region, events in rd.totals.items():
                for event in events:
                    value = rank_value(rd, region, event, collection.instant_events)
                    writer.writerow([rd.rank, region, event, value])
                writer.writerow([rd.rank, region, "count", rd.counts.get(region, 0)])


def store_papi_metrics(test, probes: Optional["ProbesConfig"], logger) -> None:
    """Merge PAPI metrics of a finished test into ``test.metadata``.

    No-op unless the probe is active and the test succeeded. Never raises:
    the probe must not fail a test.
    """
    if not papi_active(probes):
        return
    if test.metadata.get("__executor_status") != "SUCCEEDED":
        return

    papi_dir = test.execution_dir / PAPI_DIRNAME
    try:
        cfg = probes.papi
        events = list(test.papi_events())
        short = _paired_names(events, cfg)
        names = {ev: n for ev, n in zip(events, short) if n}
        # Fallback for files that do not type their events: "=instant" in the config.
        instant = {ev for ev in events if ev.endswith(INSTANT_SUFFIX)}
        collection = collect_papi(papi_dir, cfg.regions, cfg.aggregate, logger, names, instant)
        if collection is None:
            logger.warning(
                f"  [PAPI] No PAPI output found in {papi_dir / 'papi_hl_output'}. "
                "Check that KOKKOS_TOOLS_LIBS points to the PAPI Kokkos connector "
                "library (set it in probes.papi.env) and that the application ran "
                "with the sourced IOPS PAPI script."
            )
            return
        test.metadata.setdefault("metrics", {}).update(collection.metrics)
        test.metadata["__papi"] = {
            "ranks_reported": collection.ranks_reported,
            "skipped_files": [str(p) for p in collection.skipped_files],
            # Rendered events and their short names, so a cached entry can be
            # checked against the current configuration (see cache_entry_matches).
            "events": events,
            "event_names": short,
            # What the configuration asked for but no rank reported; the runner
            # stops the run when the first executed test has any of these.
            "missing_events": _missing_events(events, collection),
            "missing_regions": _missing_regions(cfg.regions, collection),
        }
    except Exception as e:
        logger.warning(f"  [PAPI] Failed to collect PAPI metrics from {papi_dir}: {e}")
        return

    csv_path = test.execution_dir / COUNTS_CSV
    try:
        _write_counts_csv(csv_path, collection)
    except Exception as e:
        logger.warning(f"  [PAPI] Failed to write {csv_path}: {e}")


def _missing_events(events, collection) -> list:
    """Configured events that no rank reported in any region.

    PAPI high-level drops an event it cannot add and runs on with the others,
    so a missing event means it was never counted.
    """
    reported = {
        event_key(ev)
        for rd in collection.ranks for evs in rd.totals.values() for ev in evs
    }
    return [ev for ev in events if event_key(ev) not in reported]


def _missing_regions(regions, collection) -> list:
    """Regions of ``probes.papi.regions`` that no rank reported (sanitized match)."""
    if not regions:
        return []
    reported = {
        sanitize_name(r)
        for rd in collection.ranks for r in list(rd.totals) + list(rd.counts)
    }
    return [r for r in regions if sanitize_name(r) not in reported]


def _paired_names(events, cfg) -> list:
    """Short name (or None) for each of ``events``, paired by position.

    Pairing by position keeps names matched when the configured events are
    templates rendered per test.
    """
    names = list(getattr(cfg, "event_names", None) or [])
    return [names[i] if i < len(names) else None for i in range(len(events))]


def cache_entry_matches(test, cached_metrics, cached_metadata) -> bool:
    """True if a cached result holds PAPI counters for ``test``'s current events.

    Used only while the probe is active: an entry cached without the probe, with
    other (rendered) events, or with other short names (so other metric names)
    must not be reused. An entry stored without names counts as the list form.
    """
    papi_meta = (cached_metadata or {}).get("__papi")
    if not isinstance(papi_meta, dict):
        return False
    events = list(test.papi_events())
    if papi_meta.get("events") != events:
        return False
    current = _paired_names(events, getattr(test, "papi_config", None))
    if papi_meta.get("event_names", [None] * len(events)) != current:
        return False
    return RANKS_REPORTED_METRIC in (cached_metrics or {})
