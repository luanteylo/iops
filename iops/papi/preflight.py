"""Pre-flight check for the ``benchmark.probes.papi`` probe."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from iops.config.models import papi_active

PERF_EVENT_PARANOID_PATH = Path("/proc/sys/kernel/perf_event_paranoid")
_HINT = "Run `papi_component_avail` and `papi_avail` to see what this system supports."
_TIMEOUT = 10


def _event_known(event: str) -> bool:
    """True if papi_avail or papi_native_avail knows the event (timeouts/errors: unknown)."""
    for tool in ("papi_avail", "papi_native_avail"):
        try:
            result = subprocess.run(
                [tool, "-e", event], capture_output=True, timeout=_TIMEOUT
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if result.returncode == 0:
            return True
    return False


def _paranoid_level():
    try:
        return int(PERF_EVENT_PARANOID_PATH.read_text().strip())
    except (OSError, ValueError):
        return None


def check_papi_compatibility(cfg, logger) -> None:
    """Warn about (or, for ``executor: local``, disable) a misconfigured PAPI probe."""
    from iops.config.loader import _is_bash_compatible

    probes = cfg.benchmark.probes
    if not papi_active(probes):
        return
    papi = probes.papi
    is_local = cfg.benchmark.executor == "local"
    failures = []   # disable on local, warn on Slurm
    warnings = []   # always only warnings

    bad_scripts = [s.name for s in cfg.scripts if not _is_bash_compatible(s.script_template)]
    if bad_scripts:
        # Non-bash scripts cannot source the probe: disabled on every executor.
        papi.enabled = False
        if logger:
            logger.warning(
                f"PAPI probe disabled: non-bash shell detected in script(s): {bad_scripts}. "
                f"The probe requires bash. {_HINT}"
            )
        return

    if shutil.which("papi_avail") is None:
        if is_local:
            failures.append("papi_avail not found in PATH")
        elif logger:
            logger.info(
                "PAPI probe: papi_avail not found on the submission host; skipping event "
                f"checks (compute nodes may provide it). {_HINT}"
            )
    else:
        unknown = []
        for ev in papi.events:
            if "{{" in ev or "{%" in ev:
                continue  # templated: only checkable after rendering
            name = ev.split("=", 1)[0].strip()
            if not _event_known(name):
                unknown.append(ev)
        if unknown:
            failures.append(f"event(s) unknown to papi_avail and papi_native_avail: {unknown}")

    connector = papi.env.get("KOKKOS_TOOLS_LIBS")
    if connector and "{{" not in connector and "{%" not in connector \
            and not Path(connector).exists():
        failures.append(f"env.KOKKOS_TOOLS_LIBS file does not exist: {connector}")

    if "KOKKOS_TOOLS_LIBS" in os.environ:
        warnings.append(
            "KOKKOS_TOOLS_LIBS is already set in the submission environment "
            f"({os.environ['KOKKOS_TOOLS_LIBS']}); probes.papi.env or the job script "
            "overrides it if they set it."
        )

    if is_local:
        level = _paranoid_level()
        if level is not None and level > 2:
            warnings.append(
                f"perf_event_paranoid is {level} (> 2, see {PERF_EVENT_PARANOID_PATH}); hardware counters are "
                "probably unavailable to unprivileged users."
            )

    if failures:
        if is_local:
            papi.enabled = False
            msg = f"PAPI probe disabled: {'; '.join(failures)}. {_HINT}"
        else:
            msg = (
                "PAPI probe pre-flight (probe stays enabled on Slurm): "
                f"{'; '.join(failures)}. {_HINT} Set probes.papi.enabled: false to silence this."
            )
        if logger:
            logger.warning(msg)
    if logger:
        for w in warnings:
            logger.warning(f"PAPI probe: {w} {_HINT}")
