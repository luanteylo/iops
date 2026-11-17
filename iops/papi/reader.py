"""Reader for PAPI high-level rank files (``papi_hl_output/rank_*.json``)."""

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Union

from iops.papi.naming import event_key, kokkos_region_name, metric_name, sanitize_name

HL_SUBDIR = "papi_hl_output"
RANK_GLOB = "rank_*.json"
COUNTS_CSV = "__iops_papi_counts.csv"
RANKS_REPORTED_METRIC = "papi_ranks_reported"
STRUCTURAL_KEYS = frozenset({"name", "parent_region_id"})
_MAX_LISTED_REGIONS = 10


@dataclass
class RankData:
    rank: str
    # region name -> event key -> value summed over all threads and instances
    totals: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # region name -> max number of instances over threads
    counts: Dict[str, int] = field(default_factory=dict)
    # region name -> event key -> number of instances carrying it (all threads)
    samples: Dict[str, Dict[str, int]] = field(default_factory=dict)
    # event key -> type from the file's event_definitions ("delta", "instant", ...)
    event_types: Dict[str, str] = field(default_factory=dict)


@dataclass
class PapiCollection:
    metrics: Dict[str, float]
    ranks: List[RankData]
    ranks_reported: int
    skipped_files: List[Path]
    # Configured events read at region end (fallback when a file gives no type)
    instant_events: Set[str] = field(default_factory=set)


def rank_value(rd: RankData, region: str, event: str, instant_events: Set[str]) -> float:
    """Per-rank value of ``event`` in ``region``.

    Counter (delta) events are summed over the region's instances. Instantaneous
    events, read once at region end, are averaged over the instances that carry
    them. An event is instantaneous when the file types it as anything but
    "delta", or, without a type in the file, when ``instant_events`` has it.
    """
    total = rd.totals[region][event]
    kind = rd.event_types.get(event)
    instant = kind != "delta" if kind is not None else event_key(event) in instant_events
    if not instant:
        return total
    return total / rd.samples[region][event]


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


def _region_names(raw_names) -> Dict[str, str]:
    """Map each region name of one rank file to the name IOPS uses for it.

    The official connector's region prefix is removed (``kokkos_region_name``),
    except when the file also has the bare name: those are two different
    measurements of the region and merging them would count it twice.
    """
    raw = set(raw_names)
    names = {}
    for name in raw:
        short = kokkos_region_name(name)
        names[name] = name if short != name and short in raw else short
    return names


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
    definitions = data.get("event_definitions")
    if isinstance(definitions, dict):
        for ev, info in definitions.items():
            if isinstance(info, dict) and isinstance(info.get("type"), str):
                result.event_types[ev] = info["type"]
    for tid, thread in threads.items():
        regions = thread.get("regions") if isinstance(thread, dict) else None
        if not isinstance(regions, dict):
            raise ValueError(f"{path.name}: thread {tid} has no 'regions' object")
        for rid, region in regions.items():
            if not isinstance(region, dict) or not isinstance(region.get("name"), str):
                raise ValueError(f"{path.name}: region {rid} has no 'name'")
    display = _region_names(
        region["name"] for thread in threads.values() for region in thread["regions"].values()
    )
    for tid, thread in threads.items():
        regions = thread["regions"]
        instances: Dict[str, int] = {}
        for rid, region in regions.items():
            name = display[region["name"]]
            instances[name] = instances.get(name, 0) + 1
            totals = result.totals.setdefault(name, {})
            samples = result.samples.setdefault(name, {})
            for key, raw in region.items():
                if key in STRUCTURAL_KEYS:
                    continue
                num = _parse_number(raw)
                if num is not None:
                    totals[key] = totals.get(key, 0) + num
                    samples[key] = samples.get(key, 0) + 1
        for name, n in instances.items():
            result.counts[name] = max(result.counts.get(name, 0), n)
    return result


_REDUCERS = {
    "sum": sum,
    "mean": lambda vals: sum(vals) / len(vals),
    "max": max,
    "min": min,
}


def collect_papi(
    papi_dir: Path,
    regions: Optional[List[str]],
    aggregate: str,
    logger,
    event_names: Optional[Dict[str, str]] = None,
    instant_events: Optional[Set[str]] = None,
) -> Optional[PapiCollection]:
    """Read ``<papi_dir>/papi_hl_output/rank_*.json`` into IOPS metrics.

    Returns None when no rank file exists. Event values are combined over the
    ranks that report them with ``aggregate`` (sum, mean, max or min); instance
    counts always use max. ``papi_ranks_reported`` counts the valid rank files.
    ``regions`` is compared on sanitized names, and each configured region no
    rank reported gets one warning. Metric names are checked once, after
    sanitizing: when two sources map to the same name the first wins and a
    warning names both. ``event_names`` maps a configured event to its short
    name, which replaces the derived event part of the metric name; matching
    ignores a ``=instant`` qualifier on either side. ``instant_events`` (event keys)
    marks events read at region end when a rank file gives no type for them;
    see ``rank_value``.
    """
    reduce_values = _REDUCERS[aggregate]
    short_of = {event_key(ev): name for ev, name in (event_names or {}).items()}
    instant = {event_key(ev) for ev in (instant_events or set())}
    out_dir = Path(papi_dir) / HL_SUBDIR
    files = sorted(out_dir.glob(RANK_GLOB)) if out_dir.is_dir() else []
    if not files:
        return None

    ranks: List[RankData] = []
    skipped: List[Path] = []
    # region -> event -> one value per rank that reports it
    values: Dict[str, Dict[str, List[float]]] = {}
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
            dest = values.setdefault(region, {})
            for ev in events:
                dest.setdefault(ev, []).append(rank_value(rd, region, ev, instant))
        for region, n in rd.counts.items():
            counts[region] = max(counts.get(region, 0), n)

    metrics: Dict[str, float] = {}
    sources: Dict[str, str] = {RANKS_REPORTED_METRIC: "the rank counter"}
    clashes: Dict[str, List[str]] = {}  # losing source -> descriptions

    def add(name: str, source: str, value: float, loser: str) -> None:
        if name in sources:
            clashes.setdefault(loser, []).append(f"{name} (kept {sources[name]})")
            return
        sources[name] = source
        metrics[name] = value

    seen = sorted(set(values) | set(counts))
    # `regions` is matched on sanitized names, like objective_metric validation.
    wanted = None if regions is None else {sanitize_name(r) for r in regions}
    for region in seen:
        if wanted is not None and sanitize_name(region) not in wanted:
            continue
        # The instance count goes first so an event named "count" cannot take it.
        add(f"papi_{sanitize_name(region)}_count", f"instance count of region {region!r}",
            counts.get(region, 0), f"region {region!r}")
        for ev, vals in sorted(values.get(region, {}).items()):
            add(metric_name(region, ev, short_of.get(event_key(ev))),
                f"event {ev!r} of region {region!r}",
                reduce_values(vals), f"region {region!r}")

    for loser, items in clashes.items():
        logger.warning(
            f"PAPI: {loser} maps to metric names already in use, dropped: "
            + ", ".join(items)
        )

    if regions is not None:
        reported = {sanitize_name(r) for r in seen}
        shown = ", ".join(repr(r) for r in seen[:_MAX_LISTED_REGIONS])
        if len(seen) > _MAX_LISTED_REGIONS:
            shown += f", ... ({len(seen)} in total)"
        for region in regions:
            if sanitize_name(region) not in reported:
                logger.warning(
                    f"PAPI: region {region!r} from probes.papi.regions was not reported "
                    f"by any rank; regions seen: {shown or 'none'}"
                )

    metrics[RANKS_REPORTED_METRIC] = len(ranks)
    return PapiCollection(
        metrics=metrics, ranks=ranks, ranks_reported=len(ranks), skipped_files=skipped,
        instant_events=instant,
    )
