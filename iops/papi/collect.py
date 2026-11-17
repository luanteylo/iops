"""Per-test collection of PAPI metrics into execution metadata."""

from __future__ import annotations

import csv
from typing import TYPE_CHECKING, Optional

from iops.papi.config import papi_active
from iops.papi.env import PAPI_DIRNAME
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
        # Pair short names with this test's events by position, so they still
        # match when the configured events are templates rendered per test.
        names = {ev: n for ev, n in zip(test.papi_events(), cfg.event_names) if n}
        # Fallback for files that do not type their events: "=instant" in the config.
        instant = {ev for ev in test.papi_events() if ev.endswith("=instant")}
        collection = collect_papi(papi_dir, cfg.regions, cfg.aggregate, logger, names, instant)
        if collection is None:
            logger.warning(
                f"  [PAPI] No PAPI output found in {papi_dir / 'papi_hl_output'}. "
                "Check that KOKKOS_TOOLS_LIBS points to the PAPI Kokkos connector "
                "library (set it in probes.papi.env) and that the application ran "
                "with the sourced IOPS PAPI script."
            )
            return
        events = list(test.papi_events())
        test.metadata.setdefault("metrics", {}).update(collection.metrics)
        test.metadata["__papi"] = {
            "ranks_reported": collection.ranks_reported,
            "skipped_files": [str(p) for p in collection.skipped_files],
            # Rendered events, so a cached entry can be checked against the
            # current configuration (see cache_entry_matches).
            "events": events,
        }
    except Exception as e:
        logger.warning(f"  [PAPI] Failed to collect PAPI metrics from {papi_dir}: {e}")
        return

    csv_path = test.execution_dir / COUNTS_CSV
    try:
        _write_counts_csv(csv_path, collection)
    except Exception as e:
        logger.warning(f"  [PAPI] Failed to write {csv_path}: {e}")


def cache_entry_matches(test, cached_metrics, cached_metadata) -> bool:
    """True if a cached result holds PAPI counters for ``test``'s current events.

    Used only while the probe is active: an entry cached without the probe, or
    with other (rendered) events, must not be reused.
    """
    papi_meta = (cached_metadata or {}).get("__papi")
    if not isinstance(papi_meta, dict):
        return False
    if papi_meta.get("events") != list(test.papi_events()):
        return False
    return RANKS_REPORTED_METRIC in (cached_metrics or {})
