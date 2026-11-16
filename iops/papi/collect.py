"""Per-test collection of PAPI metrics into execution metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from iops.papi.config import papi_active
from iops.papi.env import PAPI_DIRNAME
from iops.papi.reader import collect_papi

if TYPE_CHECKING:
    from iops.config.models import ProbesConfig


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
        collection = collect_papi(papi_dir, cfg.regions, cfg.aggregate, logger)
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
        }
    except Exception as e:
        logger.warning(f"  [PAPI] Failed to collect PAPI metrics from {papi_dir}: {e}")
