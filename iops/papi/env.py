"""Environment construction for the PAPI probe."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Dict, List, Union

from iops.config.models import PapiProbeConfig

PAPI_DIRNAME = "__iops_papi"


def build_papi_env(
    cfg: PapiProbeConfig, execution_dir: Union[str, Path], events: List[str]
) -> Dict[str, str]:
    """Ordered env: PAPI_EVENTS, PAPI_OUTPUT_DIRECTORY, PAPI_HL_VERBOSE, then cfg.env."""
    env: Dict[str, str] = {
        "PAPI_EVENTS": ",".join(events),
        "PAPI_OUTPUT_DIRECTORY": str(Path(execution_dir) / PAPI_DIRNAME),
        "PAPI_HL_VERBOSE": "1",
    }
    for key, value in cfg.env.items():
        if key in env:
            # PAPI_EVENTS / PAPI_OUTPUT_DIRECTORY are owned by IOPS (warned at config load)
            continue
        env[key] = str(value)
    return env


def render_runtime_script(env: Dict[str, str]) -> str:
    """Sourceable script exporting the env. No `set -e`, no exit."""
    lines = [
        "#!/bin/bash",
        "# IOPS PAPI probe: exports PAPI high-level API settings (generated, safe to source).",
    ]
    lines += [f"export {k}={shlex.quote(v)}" for k, v in env.items()]
    lines.append('mkdir -p "$PAPI_OUTPUT_DIRECTORY"')
    return "\n".join(lines) + "\n"


def render_inline_env(env: Dict[str, str]) -> str:
    """Space-separated, shell-quoted KEY=value pairs for use in command templates."""
    return " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
