"""Reader for PAPI high-level rank files (``papi_hl_output/rank_*.json``)."""

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Union

from iops.papi.naming import metric_name, sanitize_name

HL_SUBDIR = "papi_hl_output"
RANK_GLOB = "rank_*.json"
STRUCTURAL_KEYS = frozenset({"name", "parent_region_id"})


@dataclass
class RankData:
    rank: str
    # region name -> event key -> value summed over all threads and instances
    totals: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # region name -> max number of instances over threads
    counts: Dict[str, int] = field(default_factory=dict)


@dataclass
class PapiCollection:
    metrics: Dict[str, float]
    ranks: List[RankData]
    ranks_reported: int
    skipped_files: List[Path]


def _parse_number(value) -> Optional[Union[int, float]]:
    """Parse a PAPI value (usually a string); None if not a finite number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = value
    elif isinstance(value, str):
        text = value.strip()
        try:
            num = int(text)
        except ValueError:
            try:
                num = float(text)
            except ValueError:
                return None
    else:
        return None
    if isinstance(num, float) and not math.isfinite(num):
        return None
    return num


def read_rank_file(path: Path) -> RankData:
    """Parse one rank file. Raises ValueError on invalid JSON or shape."""
    path = Path(path)
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"cannot read {path.name}: {e}") from e

    threads = data.get("threads") if isinstance(data, dict) else None
    if not isinstance(threads, dict):
        raise ValueError(f"{path.name}: missing 'threads' object")

    rank = path.stem[len("rank_"):]
    result = RankData(rank=rank)
    for tid, thread in threads.items():
        regions = thread.get("regions") if isinstance(thread, dict) else None
        if not isinstance(regions, dict):
            raise ValueError(f"{path.name}: thread {tid} has no 'regions' object")
        instances: Dict[str, int] = {}
        for rid, region in regions.items():
            if not isinstance(region, dict) or not isinstance(region.get("name"), str):
                raise ValueError(f"{path.name}: region {rid} has no 'name'")
            name = region["name"]
            instances[name] = instances.get(name, 0) + 1
            totals = result.totals.setdefault(name, {})
            for key, raw in region.items():
                if key in STRUCTURAL_KEYS:
                    continue
                num = _parse_number(raw)
                if num is not None:
                    totals[key] = totals.get(key, 0) + num
        for name, n in instances.items():
            result.counts[name] = max(result.counts.get(name, 0), n)
    return result


def collect_papi(
    papi_dir: Path,
    regions: Optional[List[str]],
    aggregate: str,
    logger,
) -> Optional[PapiCollection]:
    """Read ``<papi_dir>/papi_hl_output/rank_*.json`` into IOPS metrics.

    Returns None when no rank file exists. Ranks are combined by sum for now
    (``aggregate`` is accepted for later tasks); instance counts use max.
    """
    out_dir = Path(papi_dir) / HL_SUBDIR
    files = sorted(out_dir.glob(RANK_GLOB)) if out_dir.is_dir() else []
    if not files:
        return None

    ranks: List[RankData] = []
    skipped: List[Path] = []
    totals: Dict[str, Dict[str, float]] = {}
    counts: Dict[str, int] = {}
    for path in files:
        try:
            rd = read_rank_file(path)
        except ValueError as e:
            logger.warning(f"PAPI: skipping invalid rank file {path}: {e}")
            skipped.append(path)
            continue
        ranks.append(rd)
        for region, events in rd.totals.items():
            dest = totals.setdefault(region, {})
            for ev, val in events.items():
                dest[ev] = dest.get(ev, 0) + val
        for region, n in rd.counts.items():
            counts[region] = max(counts.get(region, 0), n)

    metrics: Dict[str, float] = {}
    seen_regions: Dict[str, str] = {}
    for region in sorted(set(totals) | set(counts)):
        if regions is not None and region not in regions:
            continue
        key = sanitize_name(region)
        if key in seen_regions:
            logger.warning(
                f"PAPI: region {region!r} sanitizes to the same metric name as "
                f"{seen_regions[key]!r}; keeping {seen_regions[key]!r}"
            )
            continue
        seen_regions[key] = region
        seen_events: Dict[str, str] = {}
        for ev, val in sorted(totals.get(region, {}).items()):
            name = metric_name(region, ev)
            if name in seen_events:
                logger.warning(
                    f"PAPI: events {ev!r} and {seen_events[name]!r} in region "
                    f"{region!r} map to metric {name!r}; keeping the first"
                )
                continue
            seen_events[name] = ev
            metrics[name] = val
        metrics[f"papi_{key}_count"] = counts.get(region, 0)

    metrics["papi_ranks_reported"] = len(ranks)
    return PapiCollection(
        metrics=metrics, ranks=ranks, ranks_reported=len(ranks), skipped_files=skipped
    )
