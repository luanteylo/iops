"""Parsing and validation of the ``benchmark.probes.papi`` section."""

from __future__ import annotations

import re
from typing import Any, Optional

from iops.config.models import ConfigValidationError, PapiProbeConfig, ProbesConfig

ALLOWED_PAPI_KEYS = {"enabled", "events", "env", "regions", "aggregate"}
IGNORED_ENV_VARS = ("PAPI_EVENTS", "PAPI_OUTPUT_DIRECTORY")
ALLOWED_AGGREGATES = ("sum", "mean", "max", "min")

_PATH = "benchmark.probes.papi"
# Names are written unquoted into `export NAME=...` and `NAME=... cmd`.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _string_list(value: Any, key: str) -> list:
    if not isinstance(value, list) or not value:
        raise ConfigValidationError(f"{_PATH}.{key} must be a non-empty list of strings")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigValidationError(
                f"{_PATH}.{key} entries must be non-blank strings, got {item!r}"
            )
        out.append(item.strip())
    return out


def parse_papi_config(data: Any, logger) -> Optional[PapiProbeConfig]:
    """Parse ``probes.papi``. Returns None when the section is absent or null."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigValidationError(f"{_PATH} must be a mapping, got {type(data).__name__}")

    from iops.config.loader import _validate_allowed_keys
    key_errors = _validate_allowed_keys(data, ALLOWED_PAPI_KEYS, _PATH)
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigValidationError(f"{_PATH}.enabled must be a boolean, got {enabled!r}")

    if data.get("events") is None:
        raise ConfigValidationError(f"{_PATH}.events is required")
    events = _string_list(data["events"], "events")
    for event in events:
        if "," in event:
            raise ConfigValidationError(
                f"{_PATH}.events entry {event!r} contains a comma; list one event per "
                f"entry (IOPS joins them into the comma-separated PAPI_EVENTS)"
            )

    regions = None
    if data.get("regions") is not None:
        regions = _string_list(data["regions"], "regions")

    aggregate = data.get("aggregate", "sum")
    if aggregate not in ALLOWED_AGGREGATES:
        raise ConfigValidationError(
            f"{_PATH}.aggregate must be one of {list(ALLOWED_AGGREGATES)}, got {aggregate!r}"
        )

    env_raw = data.get("env")
    if env_raw is None:
        env_raw = {}
    if not isinstance(env_raw, dict):
        raise ConfigValidationError(f"{_PATH}.env must be a mapping of variable name to value")
    env = {}
    for name, value in env_raw.items():
        name = str(name)
        if not _ENV_NAME_RE.match(name):
            raise ConfigValidationError(
                f"{_PATH}.env: invalid variable name {name!r}; names must match "
                f"[A-Za-z_][A-Za-z0-9_]*"
            )
        if value is None:
            raise ConfigValidationError(
                f"{_PATH}.env.{name} has no value; give a value or remove the entry"
            )
        if name in IGNORED_ENV_VARS:
            if logger:
                logger.warning(
                    f"{_PATH}.env: ignoring {name}; IOPS sets it itself "
                    f"(events come from {_PATH}.events, output goes to the execution directory)"
                )
            continue
        env[name] = ("true" if value else "false") if isinstance(value, bool) else str(value)

    return PapiProbeConfig(
        events=events, enabled=enabled, env=env, regions=regions, aggregate=aggregate,
    )


def papi_section_present(probes: Optional[ProbesConfig]) -> bool:
    """True when a ``probes.papi`` section is configured, enabled or not."""
    return isinstance(getattr(probes, "papi", None), PapiProbeConfig)


def papi_active(probes: Optional[ProbesConfig]) -> bool:
    """True when the PAPI probe is configured and enabled."""
    papi = getattr(probes, "papi", None)
    return isinstance(papi, PapiProbeConfig) and papi.enabled is True
