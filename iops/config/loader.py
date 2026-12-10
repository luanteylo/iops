# iops/config/loader.py

"""Configuration loading and validation for IOPS benchmarks."""

from __future__ import annotations

from typing import Any, Dict, List, Set, Tuple, Optional
from pathlib import Path
import ast
import logging
import re
import yaml
import os
import subprocess
import shutil

from jinja2 import Environment, StrictUndefined, TemplateSyntaxError
from jinja2.exceptions import UndefinedError

from iops.deps import install_hint, is_available
from iops.papi.naming import event_key, sanitize_name

_log = logging.getLogger(__name__)

PYARROW_AVAILABLE = is_available("parquet")   # parquet output sinks
SKOPT_AVAILABLE = is_available("bayesian")    # Bayesian search method

from iops.config.models import (
    ConfigValidationError,
    GenericBenchmarkConfig,
    BenchmarkConfig,
    SlurmOptionsConfig,
    AllocationConfig,
    RandomSamplingConfig,
    BayesianConfig,
    ProbesConfig,
    VarConfig,
    SweepConfig,
    AdaptiveConfig,
    EscalateConfig,
    ConstraintConfig,
    CommandConfig,
    ScriptConfig,
    PostConfig,
    ParserConfig,
    MetricConfig,
    InputFileConfig,
    OutputConfig,
    OutputSinkConfig,
    ReportingConfig,
    ReportThemeConfig,
    PlotConfig,
    MetricPlotsConfig,
    SectionConfig,
    BestResultsConfig,
    PlotDefaultsConfig,
    GalleryConfig,
    HookConfig,
    HookThreshold,
    HOOK_EVENTS,
    HOOK_OUTCOMES,
    PapiProbeConfig,
    papi_active,
    papi_section_present,
)

# ----------------- Allowed Keys for Config Validation ----------------- #

# Allowed keys for each config section (used for unknown key detection)
ALLOWED_TOP_LEVEL_KEYS = {"benchmark", "vars", "command", "scripts", "output", "constraints", "reporting", "hooks", "machines"}

ALLOWED_BENCHMARK_KEYS = {
    "name", "description", "workdir", "repetitions", "cache_file",
    "search_method", "executor", "slurm_options", "executor_options",  # executor_options is deprecated
    "random_seed", "cache_exclude_vars", "exhaustive_vars", "max_core_hours", "cores_expr",
    "estimated_time_seconds", "report_vars", "bayesian_config", "random_config",
    "probes",  # New nested probe configuration
    # Deprecated fields (use probes.* instead) - kept for backwards compatibility
    "collect_system_info", "track_executions", "create_folders_upfront",
    "trace_resources", "trace_interval",
    "parallel",
}

ALLOWED_PROBES_KEYS = {"system_snapshot", "execution_index", "resource_sampling", "gpu_sampling", "io_sampling", "io_paths", "sampling_interval", "versions", "papi"}

ALLOWED_PAPI_KEYS = {"enabled", "events", "env", "regions", "aggregate"}
PAPI_IGNORED_ENV_VARS = ("PAPI_EVENTS", "PAPI_OUTPUT_DIRECTORY")
PAPI_AGGREGATES = ("sum", "mean", "max", "min")
# probes.papi.env names are written unquoted into `export NAME=...` and `NAME=... cmd`.
_PAPI_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Short event names become the event part of metric names, so they must already be
# valid there. "count" is taken by the instance-count metric papi_<region>_count.
_PAPI_EVENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_PAPI_RESERVED_EVENT_NAMES = {"count"}

ALLOWED_SLURM_OPTIONS_KEYS = {"commands", "poll_interval", "allocation"}
ALLOWED_SLURM_COMMANDS_KEYS = {"submit", "status", "info", "cancel"}
ALLOWED_ALLOCATION_KEYS = {"mode", "allocation_script", "test_timeout"}

ALLOWED_VAR_KEYS = {"type", "sweep", "adaptive", "escalate", "expr", "when", "default"}
ALLOWED_SWEEP_KEYS = {"mode", "values", "start", "end", "step"}
ALLOWED_ADAPTIVE_KEYS = {"initial", "factor", "increment", "step_expr", "stop_when", "max_iterations", "direction"}
ALLOWED_ESCALATE_KEYS = {"values"}

ALLOWED_COMMAND_KEYS = {"template", "metadata", "labels", "env"}

ALLOWED_SCRIPT_KEYS = {"name", "script_template", "submit", "post", "parser", "mpi", "inputs"}
ALLOWED_PARSER_KEYS = {"file", "metrics", "parser_script"}
ALLOWED_POST_KEYS = {"script"}
ALLOWED_METRIC_KEYS = {"name", "type", "path"}
ALLOWED_INPUT_KEYS = {"name", "template", "file", "path", "mode"}

ALLOWED_OUTPUT_KEYS = {"sink"}
ALLOWED_OUTPUT_SINK_KEYS = {"type", "path", "exclude", "include", "table", "mode"}

ALLOWED_RANDOM_CONFIG_KEYS = {"n_samples", "percentage", "fallback_to_exhaustive"}
ALLOWED_BAYESIAN_CONFIG_KEYS = {
    "n_initial_points", "n_iterations", "acquisition_func", "base_estimator",
    "xi", "kappa", "objective", "objective_metric", "fallback_to_exhaustive",
    "early_stop_on_convergence", "convergence_patience", "xi_boost_factor",
    "max_retries",
}

ALLOWED_CONSTRAINT_KEYS = {"name", "rule", "violation_policy", "description"}

ALLOWED_MACHINE_OVERRIDE_KEYS = {"benchmark", "vars", "command", "scripts", "output", "constraints", "reporting", "hooks"}

ALLOWED_HOOK_KEYS = {"name", "event", "command", "at", "every", "when", "min_tests", "timeout"}

ALLOWED_REPORTING_KEYS = {
    "enabled", "output_dir", "output_filename", "theme", "sections",
    "best_results", "metrics", "default_plots", "plot_defaults", "gallery",
}
ALLOWED_THEME_KEYS = {"style", "colors", "font_family"}
ALLOWED_SECTIONS_KEYS = {
    "test_summary", "best_results", "variable_impact", "parallel_coordinates",
    "bayesian_evolution", "bayesian_parameter_evolution", "resource_sampling", "custom_plots",
    "gallery", "versions", "hardware_counters",
}
ALLOWED_GALLERY_KEYS = {
    "enabled", "folder", "sources", "pattern", "max_width", "caption_vars", "title",
}
ALLOWED_BEST_RESULTS_KEYS = {"top_n", "show_command", "min_samples"}
ALLOWED_PLOT_DEFAULTS_KEYS = {"height", "width", "margin"}
ALLOWED_PLOT_KEYS = {
    "type", "x_var", "y_var", "z_metric", "group_by", "color_by", "size_by",
    "title", "xaxis_label", "yaxis_label", "log_x", "log_y",
    "xaxis_range", "yaxis_range", "colorscale",
    "show_error_bars", "show_outliers", "height", "width", "per_variable",
    "include_metric",
    "row_vars", "col_var", "aggregation", "show_missing", "sort_rows_by",
    "sort_cols_by", "sort_ascending",
}

# ----------------- PAPI pre-flight constants ----------------- #
PERF_EVENT_PARANOID_PATH = Path("/proc/sys/kernel/perf_event_paranoid")
_PAPI_HINT = "Run `papi_component_avail` and `papi_avail` to see what this system supports."
_PAPI_TOOL_TIMEOUT = 10


# ----------------- Helper functions ----------------- #

def _expand_path(p: str) -> Path:
    """Expand environment variables and user paths, then resolve to absolute path."""
    return Path(os.path.expandvars(p)).expanduser().resolve()


def _type_label(value: Any) -> str:
    """Human-friendly type name for error messages ('null' for None)."""
    return "null" if value is None else type(value).__name__


def _ensure_mapping(value: Any, field: str) -> None:
    """Raise ConfigValidationError if value is not a dict (mapping)."""
    if not isinstance(value, dict):
        raise ConfigValidationError(
            f"{field} must be a mapping (got {_type_label(value)})"
        )


def _ensure_list(value: Any, field: str) -> None:
    """Raise ConfigValidationError if value is not a list."""
    if not isinstance(value, list):
        raise ConfigValidationError(
            f"{field} must be a list (got {_type_label(value)})"
        )


def _render_cache_file_path(raw_path: str, benchmark_name: str, workdir: Path) -> Path:
    """Render cache_file path with Jinja2 templating, then expand to absolute path.

    Available template context: os_env, workdir, benchmark.name.

    Plain paths (no Jinja2 markers) are used as-is. Templated paths are
    rendered in strict mode so typos like '{{ benchmark.nam }}' fail loudly
    instead of silently rendering to an empty string.
    """
    # Plain path without templates: skip rendering so paths containing
    # literal braces (e.g. shell ${VAR}) keep working.
    if "{{" not in raw_path and "{%" not in raw_path:
        return _expand_path(raw_path)

    context = {
        "os_env": dict(os.environ),
        "workdir": str(workdir),
        "benchmark": {"name": benchmark_name},
    }
    try:
        rendered = _jinja_env.from_string(raw_path).render(**context)
    except TemplateSyntaxError as e:
        raise ConfigValidationError(
            f"benchmark.cache_file has invalid Jinja2 syntax: {e.message} "
            f"(value: {raw_path!r})"
        )
    except UndefinedError as e:
        raise ConfigValidationError(
            f"benchmark.cache_file references an undefined template variable: {e.message} "
            f"(value: {raw_path!r}). "
            f"Available context: os_env, workdir, benchmark.name"
        )
    if not rendered.strip():
        raise ConfigValidationError(
            f"benchmark.cache_file rendered to an empty string (value: {raw_path!r})"
        )
    return _expand_path(rendered)


def _handle_deprecated_field(data: dict, old_name: str, new_name: str, section: str = "benchmark") -> None:
    """
    Handle renamed config fields with deprecation warning.

    If old_name is present in data, emits a DeprecationWarning and copies the value
    to new_name (if new_name is not already set).

    Args:
        data: Dictionary containing config data
        old_name: Deprecated field name
        new_name: New field name to use
        section: Config section for error message (e.g., "benchmark")
    """
    if old_name in data and data[old_name] is not None:
        import warnings
        warnings.warn(
            f"{section}.{old_name} is deprecated, use {section}.{new_name} instead. "
            f"See https://iops.dev/about/deprecations for migration guide.",
            DeprecationWarning,
            stacklevel=4  # Caller -> _parse_to_config -> load_generic_config -> user code
        )
        if new_name not in data or data[new_name] is None:
            data[new_name] = data[old_name]


def _validate_allowed_keys(
    data: dict,
    allowed_keys: Set[str],
    parent_path: str = "",
) -> List[str]:
    """
    Validate that a dict only contains allowed keys.

    Returns list of error messages for unknown keys with "did you mean?" suggestions.

    Args:
        data: Dictionary to validate
        allowed_keys: Set of allowed key names
        parent_path: Full path to this section for error messages (e.g., "benchmark.slurm_options")

    Returns:
        List of error messages (empty if all keys are valid)
    """
    import difflib

    if not isinstance(data, dict):
        return []

    errors = []
    unknown = set(data.keys()) - allowed_keys

    for key in sorted(unknown):  # Sort for deterministic error messages
        # Find similar keys using difflib for "did you mean" suggestions
        matches = difflib.get_close_matches(key, allowed_keys, n=3, cutoff=0.6)

        full_path = f"{parent_path}.{key}" if parent_path else key
        if matches:
            if len(matches) > 1:
                errors.append(
                    f"Unknown key '{full_path}': did you mean '{matches[0]}' "
                    f"(other options: {', '.join(matches[1:])})"
                )
            else:
                errors.append(f"Unknown key '{full_path}': did you mean '{matches[0]}'?")
        else:
            errors.append(
                f"Unknown key '{full_path}'. Allowed keys: {sorted(allowed_keys)}"
            )

    return errors


# Jinja2 environment for template validation (matches matrix.py settings)
_jinja_env = Environment(
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
    undefined=StrictUndefined,
)


def _validate_jinja_template(
    template: str,
    field_name: str,
) -> Tuple[bool, Optional[str]]:
    """
    Validate Jinja2 template syntax without rendering.

    Args:
        template: The template string to validate
        field_name: Name of the field for error messages (e.g., "command.template")

    Returns:
        (True, None) if valid
        (False, error_message) if invalid with helpful guidance
    """
    if template is None or template == "":
        return True, None  # Optional/empty fields handled elsewhere

    if not isinstance(template, str):
        actual_type = type(template).__name__
        return False, (
            f"'{field_name}' must be a string, got {actual_type} ({template!r}). "
            f"Quote the value in YAML, e.g. '{field_name}: \"{template}\"'."
        )

    try:
        _jinja_env.parse(template)
        return True, None
    except TemplateSyntaxError as e:
        # Build helpful error message
        error_msg = f"Jinja2 syntax error in '{field_name}': {e.message}"

        # Add line info if available
        if e.lineno:
            error_msg += f" (line {e.lineno})"

        # Detect common mistake: missing spaces in {% %} tags
        # Pattern matches {%word without space after {%
        missing_space_pattern = r'\{%[a-zA-Z]|\{%-[a-zA-Z]|[a-zA-Z]%\}|[a-zA-Z]-%\}'
        if re.search(missing_space_pattern, template):
            error_msg += (
                "\n  HINT: Spaces are REQUIRED inside {% %} control tags."
                "\n  Correct: {% if condition %} ... {% endif %}"
                "\n  Wrong:   {%if condition%} ... {%endif%}"
            )

        # Detect unclosed variable tags {{ without }}
        unclosed_var_pattern = r'\{\{[^}]*$|\{\{[^}]*[^}]\n'
        if re.search(unclosed_var_pattern, template) or (template.count('{{') > template.count('}}')):
            error_msg += (
                "\n  HINT: Unclosed variable tag detected."
                "\n  Correct: {{ variable }}"
                "\n  Wrong:   {{ variable"
            )

        # Detect unclosed block tags - check for common blocks without matching end
        block_starts = re.findall(r'\{%\s*(if|for|block|macro)\b', template)
        block_ends = re.findall(r'\{%\s*end(if|for|block|macro)\b', template)
        if len(block_starts) > len(block_ends):
            error_msg += (
                "\n  HINT: Unclosed block tag detected (missing {% end... %})."
                "\n  Every {% if %} needs {% endif %}"
                "\n  Every {% for %} needs {% endfor %}"
            )

        # Detect wrong comparison operator (= instead of ==)
        wrong_equals_pattern = r'\{%\s*if\s+[^%]*[^=!<>]=[^=][^%]*%\}'
        if re.search(wrong_equals_pattern, template):
            error_msg += (
                "\n  HINT: Use '==' for comparison, not '='."
                "\n  Correct: {% if value == 'test' %}"
                "\n  Wrong:   {% if value = 'test' %}"
            )

        # Detect undefined filter (common ones users might mistype)
        undefined_filter_match = re.search(r'\|\s*(\w+)', template)
        if undefined_filter_match and 'undefined' in e.message.lower():
            filter_name = undefined_filter_match.group(1)
            error_msg += (
                f"\n  HINT: Filter '{filter_name}' may not exist."
                "\n  Common filters: default, upper, lower, int, float, round, abs"
                "\n  Example: {{ value | default('fallback') }}"
            )

        # Show the problematic part of the template if we can identify it
        if e.lineno and '\n' in template:
            lines = template.split('\n')
            if 0 < e.lineno <= len(lines):
                problem_line = lines[e.lineno - 1].strip()
                if len(problem_line) > 80:
                    problem_line = problem_line[:77] + "..."
                error_msg += f"\n  Problem line: {problem_line}"

        return False, error_msg


def _validate_step_expr_range(var_name: str, adaptive) -> None:
    """
    Catch an adaptive step_expr that fails before the probe reaches max_iterations.

    A common pattern is a step_expr that indexes a literal list, such as
    "{{ [16, 32, 64][iteration] }}". If max_iterations allows more steps than
    the list has values, the run dies partway through with a bare Jinja error.
    When the expression does not depend on 'previous', every value it will be
    asked for is known up front, so render them all here instead.

    The planner asks for iterations 1 through max_iterations - 1: the first
    value comes from 'initial', and the probe stops once the counter reaches
    max_iterations.
    """
    step_expr = adaptive.step_expr
    max_iterations = adaptive.max_iterations

    # Unbounded probes have no known endpoint, and expressions built from the
    # previous value cannot be rendered without running the benchmark.
    if max_iterations is None or "previous" in step_expr:
        return

    try:
        tmpl = _jinja_env.from_string(step_expr)
    except TemplateSyntaxError:
        return  # already reported by _validate_jinja_template

    for iteration in range(1, max_iterations):
        try:
            tmpl.render(iteration=iteration)
        except UndefinedError as e:
            detail = str(e)
            msg = (
                f"var '{var_name}' adaptive: 'step_expr' fails at iteration "
                f"{iteration}, before 'max_iterations' ({max_iterations}) is "
                f"reached: {detail}"
            )
            if "has no element" in detail or "out of range" in detail:
                msg += (
                    f"\n  'step_expr' indexes a list with fewer than "
                    f"{max_iterations} values. Set 'max_iterations' to the "
                    f"number of values in the list, or add values to the list."
                )
            raise ConfigValidationError(msg)
        except Exception:
            # Anything else needs runtime context to judge; the planner
            # reports it with the probe details attached.
            return


def validate_parser_script(
    script: str,
    *,
    require_parse_fn: bool = True,
    parse_fn_name: str = "parse",
) -> Tuple[bool, Optional[str]]:
    """
    Validate a parser_script using AST parsing (no execution).

    Returns:
        (True, None) if valid
        (False, error_message) if invalid
    """
    if not isinstance(script, str) or not script.strip():
        return False, "parser_script is empty or not a string"

    try:
        tree = ast.parse(script, filename="<parser_script>", mode="exec")
    except SyntaxError as e:
        line = (e.text or "").rstrip("\n")
        caret = ""
        if e.offset and e.offset > 0:
            caret = " " * (e.offset - 1) + "^"

        msg = (
            f"Syntax error in parser_script:\n"
            f"  Line {e.lineno}, column {e.offset}\n"
            f"  {line}\n"
            f"  {caret}\n"
            f"  {e.msg}"
        )
        return False, msg

    if require_parse_fn:
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == parse_fn_name:
                return True, None

        return (
            False,
            f"parser_script must define a top-level function "
            f"`def {parse_fn_name}(file_path):`"
        )

    return True, None


def _looks_like_file_path(content: str) -> bool:
    """
    Determine if content looks like a file path rather than inline script.

    Uses heuristics to detect file paths:
    - Single line (no newlines)
    - Common script extensions (.sh, .py, .bash, .pl, .rb)
    - Starts with path prefixes (./, ../, /, ~/)
    - Few or no Jinja2 template braces

    Args:
        content: String to check

    Returns:
        True if content appears to be a file path
    """
    if not content or "\n" in content:
        return False

    content = content.strip()

    # Jinja2 template markers mean inline content. Templated paths cannot be
    # resolved at load time (templates render later, per execution), so a
    # one-liner like "bash {{ workdir }}/run.sh" must be treated as inline.
    if "{{" in content or "{%" in content:
        return False

    # Common script file extensions
    script_extensions = (".sh", ".py", ".bash", ".pl", ".rb", ".zsh", ".fish")
    if content.endswith(script_extensions):
        return True

    # Path prefixes that indicate file paths
    path_prefixes = ("./", "../", "/", "~/")
    if content.startswith(path_prefixes):
        return True

    # Single word without spaces and special chars could be a filename
    # but we'll be conservative and only flag obvious paths
    return False


def _load_script_content(content: str, config_dir: Path, context: str = "script") -> str:
    """
    Load script content from inline text or file path.

    If content looks like a file path, attempts to load it and raises an error
    if the file doesn't exist. Otherwise, returns the content as-is (inline script).

    Args:
        content: Either inline script text or a file path
        config_dir: Directory containing the YAML config (for relative paths)
        context: Description of what's being loaded (for error messages)

    Returns:
        Script content (either from file or inline)

    Raises:
        ConfigValidationError: If content looks like a file path but file doesn't exist
    """
    if not content or not isinstance(content, str):
        return content

    content = content.strip()

    # Check if this looks like a file path
    if _looks_like_file_path(content):
        # Try relative to config directory first
        script_path = config_dir / content
        if script_path.is_file():
            with open(script_path, "r", encoding="utf-8") as f:
                return f.read()

        # Try absolute path
        abs_path = Path(content).expanduser()
        if abs_path.is_file():
            with open(abs_path, "r", encoding="utf-8") as f:
                return f.read()

        # File path looks valid but file doesn't exist - raise error
        raise ConfigValidationError(
            f"{context} appears to be a file path but the file was not found: '{content}'\n"
            f"  Searched: {script_path}\n"
            f"  Searched: {abs_path}"
        )

    # Return as inline content
    return content


def _collect_allowed_output_fields(cfg: GenericBenchmarkConfig) -> Set[str]:
    """
    Collect all valid field names that can be used in output exclude lists.

    Returns a set of allowed dotted field names like 'vars.nodes', 'metrics.bwMiB', etc.
    """
    allowed: Set[str] = set()

    # --- benchmark.* (static info about the benchmark) ---
    allowed.update({
        "benchmark.name",
        "benchmark.description",
    })

    # --- execution.* (per-execution info) ---
    # Note: execution_id and repetition are protected and cannot be excluded
    allowed.update({
        "execution.execution_id",
        "execution.repetition",
        "execution.repetitions",
        "execution.workdir",
        "execution.execution_dir",
    })

    # --- vars.<name> ---
    for vname in cfg.vars.keys():
        allowed.add(f"vars.{vname}")
        # optional shorthand support
        allowed.add(vname)

    # --- labels.<key> from command.labels (user-defined) ---
    for k in (cfg.command.labels or {}).keys():
        allowed.add(f"labels.{k}")
        # optional shorthand support
        allowed.add(k)

    # --- metrics.<name> from script parser metrics ---
    # If you have multiple scripts, union them all
    for s in cfg.scripts:
        if s.parser is None:
            continue
        for m in (s.parser.metrics or []):
            allowed.add(f"metrics.{m.name}")
            # optional shorthand support
            allowed.add(m.name)

    return allowed


def _validate_output_field_list(
    cfg: GenericBenchmarkConfig,
    fields: list[str],
    where: str,
) -> None:
    """
    Validate that all fields in the list are valid output field names.

    Supports wildcards like "benchmark.*", "vars.*", "metadata.*", "metrics.*".

    Raises ConfigValidationError if any field is invalid.
    """
    allowed = _collect_allowed_output_fields(cfg)

    # Valid prefixes for wildcards
    valid_prefixes = {"benchmark", "execution", "vars", "labels", "metadata", "metrics", "round"}

    bad: list[str] = []
    for f in fields:
        if not isinstance(f, str) or not f.strip():
            bad.append(str(f))
            continue

        # Check for wildcard patterns like "benchmark.*" or "benchmark"
        stripped = f.strip()
        if stripped.endswith(".*"):
            prefix = stripped[:-2]
            if prefix in valid_prefixes:
                continue  # Valid wildcard
        elif stripped in valid_prefixes:
            # Bare prefix like "benchmark" treated as wildcard
            continue

        # Check exact match
        if f not in allowed:
            bad.append(f)

    if bad:
        # helpful suggestions (simple prefix match)
        suggestions = []
        for b in bad[:10]:
            pref = b.split(".")[0]
            close = sorted([a for a in allowed if a.startswith(pref + ".")])[:10]
            if close:
                suggestions.append(f"- '{b}': did you mean one of {close}?")

        hint = "\n".join(suggestions)
        raise ConfigValidationError(
            f"{where} contains unknown field(s): {bad}\n"
            f"Allowed examples: {sorted(list(allowed))[:25]}...\n"
            f"Wildcards: benchmark.*, execution.*, vars.*, metadata.*, metrics.*\n"
            f"{hint}"
        )


def create_workdir(cfg: GenericBenchmarkConfig, logger, dry_run: bool = False) -> None:
    """
    Creates a new RUN directory under the configured base workdir.

    Layout:
      <base_workdir>/run_<id>/       (normal execution)
      <base_workdir>/dryrun_<id>/    (dry-run mode)
        ├── logs/
        └── runs/

    Updates cfg.benchmark.workdir to point to the new run directory.

    Args:
        cfg: The benchmark configuration
        logger: Logger instance
        dry_run: If True, use 'dryrun_' prefix instead of 'run_'
    """
    base_workdir = cfg.benchmark.workdir

    base_workdir.mkdir(parents=True, exist_ok=True)
    logger.debug(f"Base work directory: {base_workdir}")

    # Determine prefix based on mode
    prefix = "dryrun_" if dry_run else "run_"

    # Find existing directories with this prefix
    run_dirs = [
        d for d in base_workdir.iterdir()
        if d.is_dir()
        and d.name.startswith(prefix)
        and d.name.split("_", 1)[1].isdigit()
    ]

    next_id = max((int(d.name.split("_", 1)[1]) for d in run_dirs), default=0) + 1

    run_root = base_workdir / f"{prefix}{next_id:03d}"
    run_root.mkdir(parents=True, exist_ok=True)

    # Standard subfolders
    (run_root / "runs").mkdir(parents=True, exist_ok=True)
    (run_root / "logs").mkdir(parents=True, exist_ok=True)

    logger.debug(f"Created run root: {run_root}")

    # Update cfg.workdir to this run root (stable during execution)
    cfg.benchmark.workdir = run_root


def _is_bash_compatible(script_template: str) -> bool:
    """
    Check if the script is bash-compatible based on shebang.

    The system probe requires bash features (e.g., [[ ]], =~, process substitution).
    Local executor and single-allocation mode always use bash to run scripts.
    SLURM per-test mode respects the shebang.

    Args:
        script_template: The script content (to check shebang)

    Returns:
        True if bash-compatible, False otherwise
    """
    # Check the shebang
    first_line = script_template.split('\n')[0].strip() if script_template else ''
    if first_line.startswith('#!'):
        # Has shebang - check if it explicitly uses non-bash shell
        if '/sh' in first_line or 'env sh' in first_line:
            if 'bash' not in first_line:
                return False

    # No shebang or bash shebang → assume OK
    return True


def check_system_probe_compatibility(cfg: GenericBenchmarkConfig, logger) -> None:
    """
    Check if system probe is compatible with the configured scripts.

    If any script uses a non-bash shell and system_snapshot is enabled,
    disable it and warn the user.

    Args:
        cfg: The configuration object (may be modified)
        logger: Logger instance for warnings
    """
    # Check using probes config (preferred) or fall back to deprecated field
    probes = cfg.benchmark.probes
    if probes and not probes.system_snapshot:
        return  # Already disabled, nothing to check
    elif not probes and not cfg.benchmark.collect_system_info:
        return  # Already disabled (deprecated path), nothing to check

    incompatible_scripts = []
    for script in cfg.scripts:
        if not _is_bash_compatible(script.script_template):
            incompatible_scripts.append(script.name)

    if incompatible_scripts:
        # Update both new and deprecated fields for backwards compatibility
        if probes:
            probes.system_snapshot = False
        cfg.benchmark.collect_system_info = False
        if logger:
            logger.warning(
                f"System probe disabled: non-bash shell detected in script(s): {incompatible_scripts}. "
                f"The probe requires bash features. Set probes.system_snapshot: false to silence this warning."
            )


def check_resource_sampler_compatibility(cfg: GenericBenchmarkConfig, logger) -> None:
    """
    Check if resource sampler is compatible with the configured scripts.

    If any script uses a non-bash shell, disable the samplers that rely on bash
    features (resource sampling and I/O sampling) and warn the user.

    Args:
        cfg: The configuration object (may be modified)
        logger: Logger instance for warnings
    """
    # Check using probes config (preferred) or fall back to deprecated field
    probes = cfg.benchmark.probes
    resource_sampling = probes.resource_sampling if probes else cfg.benchmark.trace_resources
    io_sampling = probes.io_sampling if probes else False

    if not resource_sampling and not io_sampling:
        return  # Already disabled, nothing to check

    incompatible_scripts = []
    for script in cfg.scripts:
        if not _is_bash_compatible(script.script_template):
            incompatible_scripts.append(script.name)

    if not incompatible_scripts:
        return

    disabled = []
    if resource_sampling:
        # Update both new and deprecated fields for backwards compatibility
        if probes:
            probes.resource_sampling = False
        cfg.benchmark.trace_resources = False
        disabled.append("probes.resource_sampling")
    if io_sampling:
        probes.io_sampling = False
        disabled.append("probes.io_sampling")

    if logger:
        logger.warning(
            f"Sampler disabled ({', '.join(disabled)}): non-bash shell detected in "
            f"script(s): {incompatible_scripts}. The samplers require bash features. "
            f"Set {' / '.join(f'{name}: false' for name in disabled)} to silence this warning."
        )


def _event_known(event: str) -> bool:
    """True if papi_avail or papi_native_avail knows the event (timeouts/errors: unknown)."""
    for tool in ("papi_avail", "papi_native_avail"):
        try:
            result = subprocess.run(
                [tool, "-e", event], capture_output=True, timeout=_PAPI_TOOL_TIMEOUT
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


def check_papi_compatibility(cfg: GenericBenchmarkConfig, logger) -> None:
    """Pre-flight check of the PAPI probe on the machine where IOPS runs.

    For ``executor: local`` the tests run on this machine, so a failure (no
    ``papi_avail``, an unknown event, a missing connector) means no counters
    would be collected: raise ``ConfigValidationError`` to stop the run before
    any test starts. On Slurm the check runs on the submission host, which may
    lack PAPI, so failures are only warnings. Scripts that cannot source the
    probe (non-bash) are rejected earlier, by ``validate_generic_config``.

    Raises:
        ConfigValidationError: a failure with ``executor: local``.
    """
    probes = cfg.benchmark.probes
    if not papi_active(probes):
        return
    papi = probes.papi
    is_local = cfg.benchmark.executor == "local"
    failures = []   # abort on local, warn on Slurm
    warnings = []   # always only warnings

    if shutil.which("papi_avail") is None:
        if is_local:
            failures.append("papi_avail not found in PATH")
        elif logger:
            logger.info(
                "PAPI probe: papi_avail not found on the submission host; skipping event "
                f"checks (compute nodes may provide it). {_PAPI_HINT}"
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

    if logger:
        for w in warnings:
            logger.warning(f"PAPI probe: {w} {_PAPI_HINT}")

    if failures:
        if is_local:
            raise ConfigValidationError(
                f"PAPI probe: counters cannot be collected on this machine: "
                f"{'; '.join(failures)}. {_PAPI_HINT} Fix the PAPI setup, or set "
                "probes.papi.enabled: false to run without counters."
            )
        if logger:
            logger.warning(
                "PAPI probe pre-flight (probe stays enabled on Slurm): "
                f"{'; '.join(failures)}. {_PAPI_HINT} Set probes.papi.enabled: false to silence this."
            )


# ----------------- Machine override functions ----------------- #

def _resolve_machine_name(machine_arg: Optional[str]) -> Optional[str]:
    """Resolve the machine name from CLI arg or IOPS_MACHINE env var.

    CLI argument takes precedence over environment variable.
    Returns None if neither is set.
    """
    if machine_arg:
        return machine_arg
    return os.environ.get("IOPS_MACHINE")


def _apply_machine_override(data: Dict[str, Any], machine_name: str) -> Dict[str, Any]:
    """Apply machine-specific overrides to the raw YAML data.

    Extracts the named machine's overrides from data["machines"],
    validates the override keys, and deep-merges into the base config.

    Args:
        data: Raw parsed YAML dict (must contain "machines" section)
        machine_name: Name of the machine to apply

    Returns:
        New merged dict with machine overrides applied (machines section removed)

    Raises:
        ConfigValidationError: If machine name not found or invalid override keys
    """
    from iops.config.merge import deep_merge

    machines = data.get("machines")
    if not machines or not isinstance(machines, dict):
        raise ConfigValidationError(
            f"--machine '{machine_name}' was specified but no 'machines' section found in config"
        )

    if machine_name not in machines:
        available = sorted(machines.keys())
        raise ConfigValidationError(
            f"Unknown machine '{machine_name}'. Available machines: {available}"
        )

    override = machines[machine_name]
    if not isinstance(override, dict):
        raise ConfigValidationError(
            f"machines.{machine_name} must be a dictionary of config overrides"
        )

    # Validate override keys
    invalid_keys = set(override.keys()) - ALLOWED_MACHINE_OVERRIDE_KEYS
    if invalid_keys:
        raise ConfigValidationError(
            f"machines.{machine_name} contains invalid override keys: {sorted(invalid_keys)}. "
            f"Allowed keys: {sorted(ALLOWED_MACHINE_OVERRIDE_KEYS)}"
        )

    # Build base config (everything except machines)
    base = {k: v for k, v in data.items() if k != "machines"}

    merged = deep_merge(base, override)

    # Post-merge fixup: sweep, expr, adaptive, and escalate are mutually
    # exclusive in vars. When a machine override provides one, the others
    # must be cleared.
    override_vars = override.get("vars", {}) or {}
    merged_vars = merged.get("vars", {}) or {}
    _var_type_keys = ("sweep", "expr", "adaptive", "escalate")
    for var_name, override_var in override_vars.items():
        if not isinstance(override_var, dict) or var_name not in merged_vars:
            continue
        merged_var = merged_vars[var_name]
        if not isinstance(merged_var, dict):
            continue
        # Find which var type key the override provides
        override_type_keys = [k for k in _var_type_keys if k in override_var]
        if override_type_keys:
            # Clear any competing type keys from the merged result
            for k in _var_type_keys:
                if k not in override_type_keys and k in merged_var:
                    merged_var.pop(k)
            # 'when' and 'default' are only valid together with 'sweep'.
            # When the override replaces sweep with expr or adaptive, clear
            # any inherited when/default that the override did not set.
            if "sweep" not in override_type_keys:
                for k in ("when", "default"):
                    if k not in override_var and k in merged_var:
                        merged_var.pop(k)

    return merged


# ----------------- Main loading function ----------------- #

def _validate_structure(config_path: Path) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """
    Validate the basic structure of a YAML configuration file.

    This performs minimal validation:
    - File exists and is readable
    - Valid YAML syntax
    - Required top-level sections present

    Args:
        config_path: Path to the YAML configuration file

    Returns:
        Tuple of (data, errors):
            - data: Parsed YAML dict if successful, None if errors
            - errors: List of error messages (empty if valid)
    """
    errors: List[str] = []

    # Check file exists
    if not config_path.exists():
        return None, [f"Configuration file not found: {config_path}"]

    if not config_path.is_file():
        return None, [f"Path is not a file: {config_path}"]

    # Try to load YAML
    try:
        with open(config_path, "r") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        return None, [f"YAML syntax error: {e}"]
    except Exception as e:
        return None, [f"Failed to read configuration file: {e}"]

    if data is None:
        return None, ["Configuration file is empty"]

    if not isinstance(data, dict):
        return None, ["Configuration file must contain a YAML dictionary"]

    # Check required sections
    required_sections = ["benchmark", "vars", "command", "scripts", "output"]
    for section in required_sections:
        if section not in data:
            errors.append(f"Missing required section: '{section}'")

    if errors:
        return None, errors

    # Validate top-level keys
    key_errors = _validate_allowed_keys(data, ALLOWED_TOP_LEVEL_KEYS)
    if key_errors:
        errors.extend(key_errors)
        return None, errors

    # Validate machines section structure (even without --machine)
    if "machines" in data and data["machines"] is not None:
        machines = data["machines"]
        if not isinstance(machines, dict):
            errors.append("'machines' section must be a dictionary mapping machine names to override configs")
            return None, errors
        for machine_name, machine_data in machines.items():
            if not isinstance(machine_data, dict):
                errors.append(f"machines.{machine_name} must be a dictionary of config overrides")
                continue
            invalid_keys = set(machine_data.keys()) - ALLOWED_MACHINE_OVERRIDE_KEYS
            if invalid_keys:
                errors.append(
                    f"machines.{machine_name} contains invalid override keys: {sorted(invalid_keys)}. "
                    f"Allowed keys: {sorted(ALLOWED_MACHINE_OVERRIDE_KEYS)}"
                )
        if errors:
            return None, errors

    return data, []


def _parse_to_config(data: Dict[str, Any], config_dir: Path) -> GenericBenchmarkConfig:
    """
    Parse a YAML data dictionary into a GenericBenchmarkConfig object.

    This performs parsing only, not semantic validation. Validation is done
    separately by validate_generic_config().

    Args:
        data: Parsed YAML dictionary
        config_dir: Directory containing the config file (for resolving relative paths)

    Returns:
        GenericBenchmarkConfig object (not yet validated)

    Raises:
        KeyError: If required fields are missing
        ConfigValidationError: If data structure is invalid (e.g., constraints not a list)
    """
    # ---- benchmark ----
    b = data["benchmark"]
    _ensure_mapping(b, "benchmark")

    # Validate benchmark keys
    key_errors = _validate_allowed_keys(b, ALLOWED_BENCHMARK_KEYS, "benchmark")
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    # Handle deprecated fields (see CLAUDE.md for deprecation schedule)
    _handle_deprecated_field(b, "executor_options", "slurm_options", "benchmark")

    # Parse slurm_options if present
    slurm_options = None
    if "slurm_options" in b and b["slurm_options"] is not None:
        eo = b["slurm_options"]

        # Validate slurm_options keys
        key_errors = _validate_allowed_keys(eo, ALLOWED_SLURM_OPTIONS_KEYS, "benchmark.slurm_options")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        # Validate commands keys if present
        if "commands" in eo and eo["commands"] and isinstance(eo["commands"], dict):
            key_errors = _validate_allowed_keys(eo["commands"], ALLOWED_SLURM_COMMANDS_KEYS, "benchmark.slurm_options.commands")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

        # Parse allocation config if present
        allocation_config = None
        if "allocation" in eo and eo["allocation"]:
            alloc = eo["allocation"]

            # Validate allocation keys
            key_errors = _validate_allowed_keys(alloc, ALLOWED_ALLOCATION_KEYS, "benchmark.slurm_options.allocation")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

            allocation_config = AllocationConfig(
                mode=alloc.get("mode", "per-test"),
                allocation_script=alloc.get("allocation_script"),
                test_timeout=alloc.get("test_timeout", 3600),
            )

        slurm_options = SlurmOptionsConfig(
            commands=eo.get("commands"),
            poll_interval=eo.get("poll_interval"),
            allocation=allocation_config,
        )

    # Parse random_config if present (validation done in validate_generic_config)
    random_config = None
    search_method = b.get("search_method", "exhaustive")
    if "random_config" in b and b["random_config"] is not None:
        rc = b["random_config"]

        # Validate random_config keys
        key_errors = _validate_allowed_keys(rc, ALLOWED_RANDOM_CONFIG_KEYS, "benchmark.random_config")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        percentage = rc.get("percentage")
        if percentage is not None:
            if isinstance(percentage, bool) or not isinstance(percentage, (int, float)):
                raise ConfigValidationError(
                    f"benchmark.random_config.percentage must be a number between 0 and 1 "
                    f"(got {_type_label(percentage)}: {percentage!r}). "
                    f"Remove the quotes if the value is quoted in YAML."
                )
            if percentage > 1.0:
                raise ConfigValidationError(
                    f"benchmark.random_config.percentage must be a fraction between 0 and 1 "
                    f"(got {percentage}). For example, use 0.5 to sample 50% of the parameter "
                    f"space, or use 'n_samples' to specify an absolute number of samples."
                )
        random_config = RandomSamplingConfig(
            n_samples=rc.get("n_samples"),
            percentage=percentage,
            fallback_to_exhaustive=rc.get("fallback_to_exhaustive", True),
        )

    # Parse bayesian_config if present (validation done in validate_generic_config)
    bayesian_config = None
    if "bayesian_config" in b and b["bayesian_config"] is not None:
        bc = b["bayesian_config"]

        # Validate bayesian_config keys
        key_errors = _validate_allowed_keys(bc, ALLOWED_BAYESIAN_CONFIG_KEYS, "benchmark.bayesian_config")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        xi = bc.get("xi", 0.01)
        kappa = bc.get("kappa", 1.96)
        bayesian_config = BayesianConfig(
            n_initial_points=bc.get("n_initial_points", 5),
            n_iterations=bc.get("n_iterations", 20),
            acquisition_func=bc.get("acquisition_func", "EI"),
            base_estimator=bc.get("base_estimator", "RF"),
            xi=float(xi) if isinstance(xi, (int, float)) else xi,
            kappa=float(kappa) if isinstance(kappa, (int, float)) else kappa,
            objective=bc.get("objective", "minimize"),
            objective_metric=bc.get("objective_metric"),
            fallback_to_exhaustive=bc.get("fallback_to_exhaustive", True),
            early_stop_on_convergence=bc.get("early_stop_on_convergence", False),
            convergence_patience=bc.get("convergence_patience", 3),
            xi_boost_factor=float(bc.get("xi_boost_factor", 5.0)),
            max_retries=int(bc.get("max_retries", 10)),
        )

    # Parse probes config (new nested format) with backwards compatibility
    probes_config = None
    deprecated_probe_fields = ["collect_system_info", "track_executions", "trace_resources", "trace_interval"]
    has_deprecated_fields = any(field in b and b[field] is not None for field in deprecated_probe_fields)

    if "probes" in b and b["probes"] is not None:
        # New probes: section exists - use it
        probes_data = b["probes"]

        # Validate probes keys
        key_errors = _validate_allowed_keys(probes_data, ALLOWED_PROBES_KEYS, "benchmark.probes")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        probes_config = ProbesConfig(
            system_snapshot=probes_data.get("system_snapshot", True),
            execution_index=probes_data.get("execution_index", True),
            resource_sampling=probes_data.get("resource_sampling", False),
            gpu_sampling=probes_data.get("gpu_sampling", False),
            io_sampling=probes_data.get("io_sampling", False),
            io_paths=probes_data.get("io_paths"),
            sampling_interval=probes_data.get("sampling_interval", 1.0),
            versions=_parse_version_probe(probes_data.get("versions")),
            papi=_parse_papi_probe(probes_data.get("papi"), _log),
        )

        # Warn if old fields are also present (new takes precedence)
        if has_deprecated_fields:
            import warnings
            warnings.warn(
                "Both 'probes:' section and deprecated fields (collect_system_info, track_executions, "
                "trace_resources, trace_interval) are present. Using 'probes:' section values. "
                "Remove deprecated fields to silence this warning. "
                "See https://iops.dev/about/deprecations for migration guide.",
                DeprecationWarning,
                stacklevel=4
            )
    else:
        # No probes: section - check for deprecated fields and emit warnings
        if has_deprecated_fields:
            import warnings
            # Build list of deprecated fields that are set
            used_deprecated = [f for f in deprecated_probe_fields if f in b]
            deprecation_mapping = {
                "collect_system_info": "probes.system_snapshot",
                "track_executions": "probes.execution_index",
                "trace_resources": "probes.resource_sampling",
                "trace_interval": "probes.sampling_interval",
            }
            migration_hints = [f"  • {old} -> {deprecation_mapping[old]}" for old in used_deprecated]
            warnings.warn(
                f"Deprecated probe fields found: {used_deprecated}. "
                f"Migrate to nested probes: section:\n"
                + "\n".join(migration_hints) + "\n"
                "See https://iops.dev/about/deprecations for migration guide.",
                DeprecationWarning,
                stacklevel=4
            )

        # Create ProbesConfig from old field values
        probes_config = ProbesConfig(
            system_snapshot=b.get("collect_system_info", True),
            execution_index=b.get("track_executions", True),
            resource_sampling=b.get("trace_resources", False),
            sampling_interval=b.get("trace_interval", 1.0),
        )

    workdir = _expand_path(b["workdir"])

    # cache_file: null is treated as "not set"; empty or non-string values are rejected
    cache_file = None
    cache_file_raw = b.get("cache_file")
    if cache_file_raw is not None:
        if not isinstance(cache_file_raw, str):
            raise ConfigValidationError(
                f"benchmark.cache_file must be a path string "
                f"(got {_type_label(cache_file_raw)}: {cache_file_raw!r})"
            )
        if not cache_file_raw.strip():
            raise ConfigValidationError(
                "benchmark.cache_file must not be an empty string. "
                "Remove the field to disable caching or provide a file path."
            )
        cache_file = _render_cache_file_path(cache_file_raw, b["name"], workdir)

    benchmark = BenchmarkConfig(
        name=b["name"],
        description=b.get("description"),
        workdir=workdir,
        repetitions=b.get("repetitions", 1),
        cache_file=cache_file,
        search_method=search_method,
        executor=b.get("executor", "slurm"),
        slurm_options=slurm_options,
        random_seed=b.get("random_seed", 42),
        cache_exclude_vars=b.get("cache_exclude_vars", []),
        exhaustive_vars=b.get("exhaustive_vars"),
        max_core_hours=b.get("max_core_hours"),
        cores_expr=b.get("cores_expr"),
        estimated_time_seconds=b.get("estimated_time_seconds"),
        report_vars=b.get("report_vars"),
        bayesian_config=bayesian_config,
        random_config=random_config,
        probes=probes_config,
        # Keep old fields synced for backwards compatibility during transition
        collect_system_info=probes_config.system_snapshot,
        track_executions=probes_config.execution_index,
        create_folders_upfront=b.get("create_folders_upfront", False),
        trace_resources=probes_config.resource_sampling,
        trace_interval=probes_config.sampling_interval,
        parallel=int(b.get("parallel", 1)),
    )

    # ---- vars ----
    vars_data = data.get("vars")
    if vars_data is None:
        # 'vars:' with empty body; validate_generic_config reports the
        # "at least one variable" error with full context
        vars_data = {}
    _ensure_mapping(vars_data, "vars")

    vars_cfg: Dict[str, VarConfig] = {}
    for name, cfg in vars_data.items():
        if not isinstance(cfg, dict):
            raise ConfigValidationError(
                f"vars.{name} must be a mapping (got {_type_label(cfg)})"
            )

        # Validate var keys
        key_errors = _validate_allowed_keys(cfg, ALLOWED_VAR_KEYS, f"vars.{name}")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        sweep_cfg = None
        if "sweep" in cfg:
            s = cfg["sweep"]
            _ensure_mapping(s, f"vars.{name}.sweep")

            # Validate sweep keys
            key_errors = _validate_allowed_keys(s, ALLOWED_SWEEP_KEYS, f"vars.{name}.sweep")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

            # Normalize scalar values to a list (user-friendly: values: 2 -> values: [2])
            values = s.get("values")
            if values is not None and not isinstance(values, list):
                values = [values]
            sweep_cfg = SweepConfig(
                mode=s["mode"],
                start=s.get("start"),
                end=s.get("end"),
                step=s.get("step"),
                values=values,
            )
        adaptive_cfg = None
        if "adaptive" in cfg:
            s = cfg["adaptive"]
            _ensure_mapping(s, f"vars.{name}.adaptive")

            # Validate adaptive keys
            key_errors = _validate_allowed_keys(s, ALLOWED_ADAPTIVE_KEYS, f"vars.{name}.adaptive")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

            adaptive_cfg = AdaptiveConfig(
                initial=s.get("initial"),
                factor=s.get("factor"),
                increment=s.get("increment"),
                step_expr=s.get("step_expr"),
                stop_when=s.get("stop_when"),
                max_iterations=s.get("max_iterations"),
                direction=s.get("direction", "ascending"),
            )
        escalate_cfg = None
        if "escalate" in cfg:
            s = cfg["escalate"]
            _ensure_mapping(s, f"vars.{name}.escalate")

            # Validate escalate keys
            key_errors = _validate_allowed_keys(s, ALLOWED_ESCALATE_KEYS, f"vars.{name}.escalate")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

            values = s.get("values")
            if values is not None and not isinstance(values, list):
                values = [values]
            escalate_cfg = EscalateConfig(values=values if values is not None else [])

        vars_cfg[name] = VarConfig(
            type=cfg["type"],
            sweep=sweep_cfg,
            adaptive=adaptive_cfg,
            escalate=escalate_cfg,
            expr=cfg.get("expr"),
            when=cfg.get("when"),
            default=cfg.get("default"),
        )

    # ---- command ----
    c = data["command"]
    _ensure_mapping(c, "command")

    # Validate command keys
    key_errors = _validate_allowed_keys(c, ALLOWED_COMMAND_KEYS, "command")
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    command = CommandConfig(
        template=c["template"],
        labels=c.get("labels", {}),
        env=c.get("env", {}),
    )

    # ---- scripts ----
    scripts_data = data.get("scripts")
    if scripts_data is None:
        scripts_data = []
    _ensure_list(scripts_data, "scripts")

    scripts: List[ScriptConfig] = []
    for idx, s in enumerate(scripts_data):
        if not isinstance(s, dict):
            raise ConfigValidationError(
                f"scripts[{idx}] must be a mapping (got {_type_label(s)})"
            )

        script_name = s.get("name")
        if not isinstance(script_name, str) or not script_name.strip():
            raise ConfigValidationError(
                f"scripts[{idx}].name is required and must be a non-empty string "
                f"(got {_type_label(script_name)})"
            )

        # Validate script keys
        key_errors = _validate_allowed_keys(s, ALLOWED_SCRIPT_KEYS, f"scripts[{idx}] ({script_name})")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        # Reject deprecated mpi config
        if s.get("mpi") is not None:
            raise ConfigValidationError(
                f"scripts[{idx}] ({script_name}) has 'mpi' config which is no longer supported. "
                f"Use srun directly in script_template with Jinja2 variables. "
                f"Example: srun --nodes={{{{ nodes }}}} --ntasks-per-node={{{{ ppn }}}} {{{{ command.template }}}}"
            )

        # Load script_template (inline or from file)
        script_template = _load_script_content(
            s["script_template"], config_dir, f"scripts[{idx}].script_template"
        )

        # optional post
        post_block = s.get("post")
        post_cfg = None
        if post_block is not None:
            _ensure_mapping(post_block, f"scripts[{idx}].post")

            # Validate post keys
            key_errors = _validate_allowed_keys(post_block, ALLOWED_POST_KEYS, f"scripts[{idx}].post")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

            # YAML: post: { script: "..." }  OR post: \n  script: |
            post_script = post_block.get("script")
            if post_script:
                post_script = _load_script_content(
                    post_script, config_dir, f"scripts[{idx}].post.script"
                )
            post_cfg = PostConfig(script=post_script)

        # optional parser
        parser_block = s.get("parser")
        parser_cfg = None
        if parser_block is not None:
            _ensure_mapping(parser_block, f"scripts[{idx}].parser")

            # Validate parser keys
            key_errors = _validate_allowed_keys(parser_block, ALLOWED_PARSER_KEYS, f"scripts[{idx}].parser")
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))

            metrics_data = parser_block.get("metrics")
            if metrics_data is None:
                metrics_data = []
            _ensure_list(metrics_data, f"scripts[{idx}].parser.metrics")

            # Validate metric keys
            for m_idx, m in enumerate(metrics_data):
                _ensure_mapping(m, f"scripts[{idx}].parser.metrics[{m_idx}]")
                key_errors = _validate_allowed_keys(m, ALLOWED_METRIC_KEYS, f"scripts[{idx}].parser.metrics[{m_idx}]")
                if key_errors:
                    raise ConfigValidationError("\n".join(key_errors))

            metrics_cfg = [
                MetricConfig(
                    name=m["name"],
                    path=m.get("path"),
                )
                for m in metrics_data
            ]
            # Load parser_script (inline or from file)
            parser_script = parser_block.get("parser_script")
            if parser_script:
                parser_script = _load_script_content(
                    parser_script, config_dir, f"scripts[{idx}].parser.parser_script"
                )

            parser_cfg = ParserConfig(
                file=parser_block["file"],
                metrics=metrics_cfg,
                parser_script=parser_script,
            )

        # optional inputs: list of files generated before script execution
        inputs_cfg: List[InputFileConfig] = []
        inputs_block = s.get("inputs")
        if inputs_block is not None:
            if not isinstance(inputs_block, list):
                raise ConfigValidationError(
                    f"scripts[{idx}] ({script_name}).inputs must be a list, got {type(inputs_block).__name__}"
                )
            for in_idx, inp in enumerate(inputs_block):
                if not isinstance(inp, dict):
                    raise ConfigValidationError(
                        f"scripts[{idx}] ({script_name}).inputs[{in_idx}] must be a mapping"
                    )
                key_errors = _validate_allowed_keys(
                    inp, ALLOWED_INPUT_KEYS, f"scripts[{idx}] ({script_name}).inputs[{in_idx}]"
                )
                if key_errors:
                    raise ConfigValidationError("\n".join(key_errors))

                # Load template content (inline) or read from external file
                template_content = inp.get("template")
                file_ref = inp.get("file")
                if template_content is not None and file_ref is not None:
                    raise ConfigValidationError(
                        f"scripts[{idx}] ({script_name}).inputs[{in_idx}] must specify "
                        f"exactly one of 'template' or 'file', not both"
                    )
                if template_content is None and file_ref is None:
                    raise ConfigValidationError(
                        f"scripts[{idx}] ({script_name}).inputs[{in_idx}] must specify "
                        f"either 'template' (inline content) or 'file' (path to template file)"
                    )

                if file_ref is not None:
                    # 'file' is an explicit declaration that the value is a path,
                    # so always read it (bypassing _load_script_content's heuristic).
                    rel = config_dir / file_ref
                    abs_path = Path(file_ref).expanduser()
                    if rel.is_file():
                        template_content = rel.read_text(encoding="utf-8")
                    elif abs_path.is_file():
                        template_content = abs_path.read_text(encoding="utf-8")
                    else:
                        raise ConfigValidationError(
                            f"scripts[{idx}] ({script_name}).inputs[{in_idx}].file "
                            f"not found: '{file_ref}'\n"
                            f"  Searched: {rel}\n"
                            f"  Searched: {abs_path}"
                        )

                inputs_cfg.append(
                    InputFileConfig(
                        name=inp.get("name"),
                        template=template_content,
                        file=None,  # always materialized into `template` after load
                        path=inp.get("path"),
                        mode=inp.get("mode"),
                    )
                )

        scripts.append(
            ScriptConfig(
                name=script_name,
                script_template=script_template,
                post=post_cfg,
                parser=parser_cfg,
                inputs=inputs_cfg,
            )
        )

    # ---- output ----
    output_data = data["output"]
    _ensure_mapping(output_data, "output")

    # Validate output keys
    key_errors = _validate_allowed_keys(output_data, ALLOWED_OUTPUT_KEYS, "output")
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    out = output_data["sink"]
    _ensure_mapping(out, "output.sink")

    # Handle deprecated output.sink.mode field
    if "mode" in out and out["mode"] is not None:
        import warnings
        warnings.warn(
            "output.sink.mode is deprecated and will be removed in version 3.7. "
            "IOPS now always appends results to the output file. "
            "See https://iops.dev/about/deprecations for details.",
            DeprecationWarning,
            stacklevel=4
        )

    # Validate output.sink keys
    key_errors = _validate_allowed_keys(out, ALLOWED_OUTPUT_SINK_KEYS, "output.sink")
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    # output.sink.include is accepted for backwards compatibility but never
    # implemented; warn so users do not silently rely on it
    if "include" in out and out["include"] is not None:
        import warnings
        warnings.warn(
            "output.sink.include is not supported and will be ignored. "
            "All fields are written by default; use output.sink.exclude to remove fields.",
            UserWarning,
            stacklevel=4
        )

    output_type = out["type"]

    # Default path based on output type
    default_paths = {
        "csv": "{{ workdir }}/results.csv",
        "parquet": "{{ workdir }}/results.parquet",
        "sqlite": "{{ workdir }}/results.db",
    }
    default_path = default_paths.get(output_type, "{{ workdir }}/results.csv")

    output = OutputConfig(
        sink=OutputSinkConfig(
            type=output_type,
            path=out.get("path", default_path),
            exclude=out.get("exclude", []) or [],
            table=out.get("table", "results"),
        )
    )

    # Parse constraints (optional section)
    constraints_data = data.get("constraints")
    if constraints_data is None:
        constraints_data = []
    _ensure_list(constraints_data, "constraints")

    constraints = []
    for idx, c_data in enumerate(constraints_data):
        if not isinstance(c_data, dict):
            raise ConfigValidationError(
                f"constraints[{idx}] must be a mapping (got {_type_label(c_data)})"
            )

        # Validate constraint keys
        key_errors = _validate_allowed_keys(c_data, ALLOWED_CONSTRAINT_KEYS, f"constraints[{idx}]")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        constraints.append(ConstraintConfig(
            name=c_data.get("name", f"constraint_{idx}"),
            rule=c_data["rule"],  # required
            violation_policy=c_data.get("violation_policy", "skip"),
            description=c_data.get("description"),
        ))

    # ---- reporting (optional) ----
    reporting_cfg = None
    if "reporting" in data and data["reporting"] is not None:
        reporting_cfg = _parse_reporting_config(data["reporting"])

    # ---- hooks (optional) ----
    hooks = _parse_hooks(data.get("hooks"))

    return GenericBenchmarkConfig(
        benchmark=benchmark,
        vars=vars_cfg,
        constraints=constraints,
        command=command,
        scripts=scripts,
        output=output,
        reporting=reporting_cfg,
        hooks=hooks,
    )


def _validate_hooks(cfg: GenericBenchmarkConfig) -> None:
    """Semantic validation of the 'hooks' section."""
    from iops.execution.hooks import render_hook_command, sample_hook_context

    threshold_events = ("progress", "failures", "consecutive_failures")
    seen: Set[str] = set()

    for idx, hook in enumerate(cfg.hooks):
        where = f"hooks[{idx}] ('{hook.name}')"

        if hook.name in seen:
            raise ConfigValidationError(f"{where}: duplicate hook name '{hook.name}'")
        seen.add(hook.name)

        if hook.event is None:
            raise ConfigValidationError(
                f"{where} is missing 'event'. Valid events: {', '.join(HOOK_EVENTS)}"
            )
        if hook.event not in HOOK_EVENTS:
            raise ConfigValidationError(
                f"{where}.event must be one of {', '.join(HOOK_EVENTS)} (got '{hook.event}')"
            )

        ok, err = _validate_jinja_template(hook.command, f"{where}.command")
        if not ok:
            raise ConfigValidationError(err)
        if hook.command is None or not str(hook.command).strip():
            raise ConfigValidationError(f"{where}.command must not be empty")

        if hook.event in threshold_events:
            if not hook.at and hook.every is None:
                raise ConfigValidationError(
                    f"{where}: '{hook.event}' hooks need 'at' and/or 'every' to say when they fire"
                )
        elif hook.at or hook.every is not None:
            raise ConfigValidationError(
                f"{where}: 'at' and 'every' do not apply to '{hook.event}' hooks"
            )

        thresholds = [(f"{where}.at", t) for t in hook.at]
        if hook.every is not None:
            thresholds.append((f"{where}.every", hook.every))
        for field_name, t in thresholds:
            if t.percent:
                if hook.event == "consecutive_failures":
                    raise ConfigValidationError(
                        f"{field_name}: consecutive_failures takes counts only (got '{t}')"
                    )
                if not 0 < t.value <= 100:
                    raise ConfigValidationError(
                        f"{field_name}: percentage must be greater than 0% and at most 100% (got '{t}')"
                    )
            elif t.value < 1:
                raise ConfigValidationError(f"{field_name}: count must be at least 1 (got {t})")
        if hook.event == "failures" and hook.every is not None and hook.every.percent:
            raise ConfigValidationError(
                f"{where}.every: the failure rate can go down as well as up, so a repeating "
                f"percentage is ambiguous. Use 'at' with a list of percentages, or a count for 'every'"
            )

        if hook.when is not None:
            if hook.event != "finish":
                raise ConfigValidationError(f"{where}: 'when' only applies to 'finish' hooks")
            invalid = [w for w in hook.when if w not in HOOK_OUTCOMES]
            if invalid or not hook.when:
                raise ConfigValidationError(
                    f"{where}.when must list outcomes from {', '.join(HOOK_OUTCOMES)} (got {hook.when})"
                )

        if hook.min_tests < 1:
            raise ConfigValidationError(f"{where}.min_tests must be at least 1 (got {hook.min_tests})")
        if hook.timeout <= 0:
            raise ConfigValidationError(f"{where}.timeout must be positive (got {hook.timeout:g})")

        # Render against a sample context to catch misspelled context names
        # (e.g. {{ progres.total }}) at check time rather than mid-run
        try:
            render_hook_command(
                hook.command,
                sample_hook_context(hook, cfg.benchmark.name, Path(cfg.benchmark.workdir)),
            )
        except Exception as e:
            raise ConfigValidationError(
                f"{where}.command cannot be rendered: {e}. Hook commands see the run context "
                f"(event, progress, run, benchmark, workdir, report_path, hostname, message, os_env), "
                f"not the benchmark variables"
            )


def _parse_hook_threshold(value: Any, field: str) -> HookThreshold:
    """Parse a hook threshold: an integer count, or a string percentage like "25%"."""
    if isinstance(value, bool):
        raise ConfigValidationError(
            f"{field} must be an integer count or a percentage string like \"25%\" (got {value!r})"
        )
    if isinstance(value, int):
        return HookThreshold(value=float(value), percent=False)
    if isinstance(value, str) and value.strip().endswith("%"):
        number = value.strip()[:-1].strip()
        try:
            return HookThreshold(value=float(number), percent=True)
        except ValueError:
            pass
    if isinstance(value, float):
        raise ConfigValidationError(
            f"{field} must be an integer count; write percentages as a string, "
            f"e.g. \"{value:g}%\" (got {value!r})"
        )
    raise ConfigValidationError(
        f"{field} must be an integer count or a percentage string like \"25%\" (got {value!r})"
    )


def _parse_hooks(hooks_data: Any) -> List[HookConfig]:
    """Parse the optional top-level 'hooks' list. Semantics are checked in validate_generic_config."""
    if hooks_data is None:
        return []
    _ensure_list(hooks_data, "hooks")

    hooks: List[HookConfig] = []
    for idx, h in enumerate(hooks_data):
        where = f"hooks[{idx}]"
        if not isinstance(h, dict):
            raise ConfigValidationError(f"{where} must be a mapping (got {_type_label(h)})")

        # YAML 1.1 reads a bare 'on' key as the boolean True
        if True in h:
            raise ConfigValidationError(
                f"{where} has an 'on' key, which YAML reads as the boolean true. "
                f"Use 'event:' to name the event."
            )

        key_errors = _validate_allowed_keys(h, ALLOWED_HOOK_KEYS, where)
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))

        name = h.get("name") or f"hook_{idx}"
        where = f"hooks[{idx}] ('{name}')"

        at_raw = h.get("at")
        if at_raw is None:
            at_raw = []
        elif not isinstance(at_raw, list):
            at_raw = [at_raw]
        at = [_parse_hook_threshold(v, f"{where}.at") for v in at_raw]

        every = None
        if h.get("every") is not None:
            every = _parse_hook_threshold(h["every"], f"{where}.every")

        when = h.get("when")
        if when is not None and not isinstance(when, list):
            when = [when]

        min_tests = h.get("min_tests", 10)
        if isinstance(min_tests, bool) or not isinstance(min_tests, int):
            raise ConfigValidationError(f"{where}.min_tests must be an integer (got {min_tests!r})")

        timeout = h.get("timeout", 60)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ConfigValidationError(f"{where}.timeout must be a number of seconds (got {timeout!r})")

        hooks.append(HookConfig(
            name=str(name),
            event=h.get("event"),
            command=h.get("command"),
            at=at,
            every=every,
            when=when,
            min_tests=min_tests,
            timeout=float(timeout),
        ))
    return hooks


def load_generic_config(
    config_path: Path, logger, dry_run: bool = False, machine: Optional[str] = None,
    create_dirs: bool = True,
) -> GenericBenchmarkConfig:
    """
    Load and parse a YAML configuration file into a GenericBenchmarkConfig object.

    This is the main entry point for loading configurations. It:
    1. Validates structure (file exists, valid YAML, required sections)
    2. Applies machine override (if --machine or IOPS_MACHINE)
    3. Parses into config objects
    4. Validates semantics (single source of truth: validate_generic_config)
    5. Creates workdir

    Args:
        config_path: Path to the YAML configuration file
        logger: Logger instance for debug messages
        dry_run: If True, create 'dryrun_' folders instead of 'run_' folders
        machine: Machine name for config overrides (or use IOPS_MACHINE env var)
        create_dirs: If False, skip step 5 and leave the filesystem untouched
            (workdir stays the configured base, not a run folder)

    Returns:
        Validated GenericBenchmarkConfig object with workdir created

    Raises:
        ConfigValidationError: If configuration is invalid
    """
    # 1. Structural validation
    data, errors = _validate_structure(config_path)
    if errors:
        raise ConfigValidationError("\n".join(errors))

    # 2. Apply machine override if specified
    machine_name = _resolve_machine_name(machine)
    has_machines = "machines" in data and isinstance(data.get("machines"), dict) and data["machines"]

    if machine_name:
        if not has_machines:
            # Same friendly error as _apply_machine_override (covers missing
            # and null/empty machines sections)
            raise ConfigValidationError(
                f"--machine '{machine_name}' was specified but no 'machines' section found in config"
            )
        available = sorted(data["machines"].keys())
        logger.info(f"Machine profile: '{machine_name}' (available: {', '.join(available)})")
        data = _apply_machine_override(data, machine_name)
    elif has_machines:
        available = sorted(data["machines"].keys())
        logger.warning(
            f"Config defines machine profiles: {', '.join(available)}, "
            f"but no machine was selected (via --machine or IOPS_MACHINE env var). "
            f"Running with base configuration."
        )
        data.pop("machines", None)
    else:
        data.pop("machines", None)

    # 3. Parse to config object
    config_dir = config_path.parent
    cfg = _parse_to_config(data, config_dir)

    # 4. Semantic validation (single source of truth)
    validate_generic_config(cfg)

    # 5. Create workdir (side effect)
    if create_dirs:
        create_workdir(cfg, logger, dry_run=dry_run)

    return cfg


def _parse_version_probe(versions_data: Any) -> Optional[Dict[str, str]]:
    """
    Validate and normalize the ``benchmark.probes.versions`` mapping.

    Expects a mapping of component name -> shell command that prints a version.
    Returns None when no versions are configured.
    """
    if versions_data is None:
        return None
    if not isinstance(versions_data, dict):
        raise ConfigValidationError(
            "benchmark.probes.versions must be a mapping of component name to a shell "
            f"command string (got {type(versions_data).__name__})."
        )
    parsed: Dict[str, str] = {}
    for name, command in versions_data.items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigValidationError(
                "benchmark.probes.versions keys must be non-empty strings (component names)."
            )
        if not isinstance(command, str) or not command.strip():
            raise ConfigValidationError(
                f"benchmark.probes.versions['{name}'] must be a non-empty shell command string."
            )
        parsed[name] = command
    return parsed


def _parse_papi_string_list(value: Any, key: str) -> List[str]:
    """Validate a non-empty list of non-blank strings under ``probes.papi``."""
    path = f"benchmark.probes.papi.{key}"
    if not isinstance(value, list) or not value:
        raise ConfigValidationError(f"{path} must be a non-empty list of strings")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigValidationError(f"{path} entries must be non-blank strings, got {item!r}")
        out.append(item.strip())
    return out


def _parse_papi_named_events(mapping: dict) -> Tuple[List[str], List[Optional[str]]]:
    """Parse the mapping form ``{short_name: "PAPI event"}`` into (events, names)."""
    path = "benchmark.probes.papi.events"
    if not mapping:
        raise ConfigValidationError(f"{path} must not be empty")
    events, names = [], []
    for name, event in mapping.items():
        if not isinstance(name, str) or not _PAPI_EVENT_NAME_RE.match(name):
            raise ConfigValidationError(
                f"{path}: invalid name {name!r}; short names must match "
                f"[a-z][a-z0-9_]* (they become part of metric names)"
            )
        if name in _PAPI_RESERVED_EVENT_NAMES:
            raise ConfigValidationError(
                f"{path}: {name!r} cannot be used as a short name; "
                f"papi_<region>_{name} is the region's instance count"
            )
        if not isinstance(event, str) or not event.strip():
            raise ConfigValidationError(f"{path}.{name} must be a PAPI event name")
        events.append(event.strip())
        names.append(name)
    return events, names


def _parse_papi_probe(data: Any, logger) -> Optional[PapiProbeConfig]:
    """
    Validate and normalize the ``benchmark.probes.papi`` section.

    Returns None when the section is absent or null.
    """
    path = "benchmark.probes.papi"
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigValidationError(f"{path} must be a mapping, got {type(data).__name__}")

    key_errors = _validate_allowed_keys(data, ALLOWED_PAPI_KEYS, path)
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigValidationError(f"{path}.enabled must be a boolean, got {enabled!r}")

    if data.get("events") is None:
        raise ConfigValidationError(f"{path}.events is required")
    if isinstance(data["events"], dict):
        events, event_names = _parse_papi_named_events(data["events"])
    else:
        events = _parse_papi_string_list(data["events"], "events")
        event_names = [None] * len(events)
    seen = set()
    for event in events:
        if "," in event:
            raise ConfigValidationError(
                f"{path}.events entry {event!r} contains a comma; list one event per "
                f"entry (IOPS joins them into the comma-separated PAPI_EVENTS)"
            )
        # "x" and "x=instant" are the same PAPI event.
        if event_key(event) in seen:
            raise ConfigValidationError(f"{path}.events: {event!r} is listed more than once")
        seen.add(event_key(event))

    regions = None
    if data.get("regions") is not None:
        regions = _parse_papi_string_list(data["regions"], "regions")

    aggregate = data.get("aggregate", "sum")
    if aggregate not in PAPI_AGGREGATES:
        raise ConfigValidationError(
            f"{path}.aggregate must be one of {list(PAPI_AGGREGATES)}, got {aggregate!r}"
        )

    env_raw = data.get("env")
    if env_raw is None:
        env_raw = {}
    if not isinstance(env_raw, dict):
        raise ConfigValidationError(f"{path}.env must be a mapping of variable name to value")
    env = {}
    for name, value in env_raw.items():
        name = str(name)
        if not _PAPI_ENV_NAME_RE.match(name):
            raise ConfigValidationError(
                f"{path}.env: invalid variable name {name!r}; names must match "
                f"[A-Za-z_][A-Za-z0-9_]*"
            )
        if value is None:
            raise ConfigValidationError(
                f"{path}.env.{name} has no value; give a value or remove the entry"
            )
        if name in PAPI_IGNORED_ENV_VARS:
            if logger:
                logger.warning(
                    f"{path}.env: ignoring {name}; IOPS sets it itself "
                    f"(events come from {path}.events, output goes to the execution directory)"
                )
            continue
        env[name] = ("true" if value else "false") if isinstance(value, bool) else str(value)

    return PapiProbeConfig(
        events=events, enabled=enabled, env=env, regions=regions, aggregate=aggregate,
        event_names=event_names,
    )


def _parse_gallery_config(data: Any) -> GalleryConfig:
    """Parse and validate the ``reporting.gallery`` section."""
    if not isinstance(data, dict):
        raise ConfigValidationError("reporting.gallery must be a mapping.")

    key_errors = _validate_allowed_keys(data, ALLOWED_GALLERY_KEYS, "reporting.gallery")
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    sources = data.get("sources")
    if sources is not None and (
        not isinstance(sources, list)
        or not all(isinstance(s, str) and s.strip() for s in sources)
    ):
        raise ConfigValidationError(
            "reporting.gallery.sources must be a list of non-empty path templates."
        )

    caption_vars = data.get("caption_vars")
    if caption_vars is not None and (
        not isinstance(caption_vars, list)
        or not all(isinstance(v, str) for v in caption_vars)
    ):
        raise ConfigValidationError(
            "reporting.gallery.caption_vars must be a list of variable names."
        )

    max_width = data.get("max_width")
    if max_width is not None and (
        not isinstance(max_width, int) or isinstance(max_width, bool) or max_width <= 0
    ):
        raise ConfigValidationError(
            "reporting.gallery.max_width must be a positive integer (pixels)."
        )

    # Downscaling needs Pillow, which is an optional dependency. Flag it now so the
    # user is not told after a long run that images were embedded at full size.
    if max_width is not None and data.get("enabled", False) and not is_available("gallery"):
        import warnings
        from iops.deps import install_hint
        warnings.warn(
            "reporting.gallery.max_width is set but Pillow is not installed; "
            "gallery images will be embedded at full size. "
            f"Install it with: {install_hint(['gallery'])}",
            UserWarning,
            stacklevel=4,
        )

    return GalleryConfig(
        enabled=data.get("enabled", False),
        folder=data.get("folder", "images"),
        sources=sources,
        pattern=data.get("pattern", "*.png"),
        max_width=max_width,
        caption_vars=caption_vars,
        title=data.get("title", "Image Gallery"),
    )


def _parse_axis_range(plot_data: dict, axis: str, context: str) -> Optional[List[float]]:
    """
    Validate and return a plot's axis limits, or None when unset.

    The limits are written in data units even for a logarithmic axis, where
    Plotly itself expects powers of ten; the conversion happens at render time
    so that the configuration stays readable.
    """
    key = f"{axis}axis_range"
    value = plot_data.get(key)
    if value is None:
        return None

    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ConfigValidationError(
            f"{context}.{key} must be a list of two numbers [min, max]"
        )

    limits = []
    for bound in value:
        if isinstance(bound, bool) or not isinstance(bound, (int, float)):
            raise ConfigValidationError(
                f"{context}.{key} bounds must be numbers, got {bound!r}"
            )
        limits.append(float(bound))

    low, high = limits
    if low >= high:
        raise ConfigValidationError(
            f"{context}.{key} must have min < max, got [{low}, {high}]"
        )

    if plot_data.get(f"log_{axis}", False) and low <= 0:
        raise ConfigValidationError(
            f"{context}.{key} must be positive when log_{axis} is true "
            f"(a logarithmic axis cannot show {low})"
        )

    return limits


def _parse_reporting_config(data: Dict[str, Any]) -> ReportingConfig:
    """
    Parse reporting configuration dictionary into ReportingConfig dataclass.

    Args:
        data: Dictionary containing reporting configuration

    Returns:
        ReportingConfig instance

    Raises:
        ConfigValidationError: If configuration is invalid
    """
    _ensure_mapping(data, "reporting")

    # Validate top-level reporting keys
    key_errors = _validate_allowed_keys(data, ALLOWED_REPORTING_KEYS, "reporting")
    if key_errors:
        raise ConfigValidationError("\n".join(key_errors))

    # Parse theme (optional)
    theme_cfg = ReportThemeConfig()
    if "theme" in data and data["theme"] is not None:
        theme_data = data["theme"]
        _ensure_mapping(theme_data, "reporting.theme")
        key_errors = _validate_allowed_keys(theme_data, ALLOWED_THEME_KEYS, "reporting.theme")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))
        theme_cfg = ReportThemeConfig(
            style=theme_data.get("style", "plotly_white"),
            colors=theme_data.get("colors"),
            font_family=theme_data.get("font_family", "Segoe UI, Tahoma, Geneva, Verdana, sans-serif"),
        )

    # Parse sections (optional)
    sections_cfg = SectionConfig()
    if "sections" in data and data["sections"] is not None:
        sections_data = data["sections"]
        _ensure_mapping(sections_data, "reporting.sections")
        key_errors = _validate_allowed_keys(sections_data, ALLOWED_SECTIONS_KEYS, "reporting.sections")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))
        sections_cfg = SectionConfig(
            test_summary=sections_data.get("test_summary", True),
            best_results=sections_data.get("best_results", True),
            variable_impact=sections_data.get("variable_impact", True),
            parallel_coordinates=sections_data.get("parallel_coordinates", True),
            bayesian_evolution=sections_data.get("bayesian_evolution", True),
            bayesian_parameter_evolution=sections_data.get("bayesian_parameter_evolution", False),
            resource_sampling=sections_data.get("resource_sampling", True),
            custom_plots=sections_data.get("custom_plots", True),
            gallery=sections_data.get("gallery", True),
            versions=sections_data.get("versions", True),
            hardware_counters=sections_data.get("hardware_counters", True),
        )

    # Parse best_results config (optional)
    best_results_cfg = BestResultsConfig()
    if "best_results" in data and data["best_results"] is not None:
        br_data = data["best_results"]
        _ensure_mapping(br_data, "reporting.best_results")
        key_errors = _validate_allowed_keys(br_data, ALLOWED_BEST_RESULTS_KEYS, "reporting.best_results")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))
        best_results_cfg = BestResultsConfig(
            top_n=br_data.get("top_n", 5),
            show_command=br_data.get("show_command", True),
            min_samples=br_data.get("min_samples", 1),
        )

    # Parse plot_defaults (optional)
    plot_defaults_cfg = PlotDefaultsConfig()
    if "plot_defaults" in data and data["plot_defaults"] is not None:
        pd_data = data["plot_defaults"]
        _ensure_mapping(pd_data, "reporting.plot_defaults")
        key_errors = _validate_allowed_keys(pd_data, ALLOWED_PLOT_DEFAULTS_KEYS, "reporting.plot_defaults")
        if key_errors:
            raise ConfigValidationError("\n".join(key_errors))
        plot_defaults_cfg = PlotDefaultsConfig(
            height=pd_data.get("height", 500),
            width=pd_data.get("width"),
            margin=pd_data.get("margin"),
        )

    # Parse per-metric plots (optional)
    metrics_cfg: Dict[str, MetricPlotsConfig] = {}
    if "metrics" in data and data["metrics"] is not None:
        _ensure_mapping(data["metrics"], "reporting.metrics")
        for metric_name, metric_data in data["metrics"].items():
            if metric_data is None:
                continue
            _ensure_mapping(metric_data, f"reporting.metrics.{metric_name}")
            if "plots" not in metric_data or metric_data["plots"] is None:
                continue
            _ensure_list(metric_data["plots"], f"reporting.metrics.{metric_name}.plots")

            plots = []
            for plot_idx, plot_data in enumerate(metric_data["plots"]):
                _ensure_mapping(plot_data, f"reporting.metrics.{metric_name}.plots[{plot_idx}]")
                context = f"reporting.metrics.{metric_name}.plots[{plot_idx}]"
                key_errors = _validate_allowed_keys(
                    plot_data, ALLOWED_PLOT_KEYS, context
                )
                if key_errors:
                    raise ConfigValidationError("\n".join(key_errors))
                plot_cfg = PlotConfig(
                    type=plot_data["type"],
                    x_var=plot_data.get("x_var"),
                    y_var=plot_data.get("y_var"),
                    z_metric=plot_data.get("z_metric"),
                    group_by=plot_data.get("group_by"),
                    color_by=plot_data.get("color_by"),
                    size_by=plot_data.get("size_by"),
                    title=plot_data.get("title"),
                    xaxis_label=plot_data.get("xaxis_label"),
                    yaxis_label=plot_data.get("yaxis_label"),
                    log_x=plot_data.get("log_x", False),
                    log_y=plot_data.get("log_y", False),
                    xaxis_range=_parse_axis_range(plot_data, "x", context),
                    yaxis_range=_parse_axis_range(plot_data, "y", context),
                    colorscale=plot_data.get("colorscale", "Viridis"),
                    show_error_bars=plot_data.get("show_error_bars", True),
                    show_outliers=plot_data.get("show_outliers", True),
                    height=plot_data.get("height"),
                    width=plot_data.get("width"),
                    per_variable=plot_data.get("per_variable", False),
                    include_metric=plot_data.get("include_metric", True),
                    row_vars=plot_data.get("row_vars"),
                    col_var=plot_data.get("col_var"),
                    aggregation=plot_data.get("aggregation", "mean"),
                    show_missing=plot_data.get("show_missing", True),
                    sort_rows_by=plot_data.get("sort_rows_by", "index"),
                    sort_cols_by=plot_data.get("sort_cols_by", "index"),
                    sort_ascending=plot_data.get("sort_ascending", False),
                )
                plots.append(plot_cfg)

            metrics_cfg[metric_name] = MetricPlotsConfig(plots=plots)

    # Parse default_plots (optional)
    default_plots = []
    if "default_plots" in data and data["default_plots"] is not None:
        _ensure_list(data["default_plots"], "reporting.default_plots")
        for plot_idx, plot_data in enumerate(data["default_plots"]):
            _ensure_mapping(plot_data, f"reporting.default_plots[{plot_idx}]")
            context = f"reporting.default_plots[{plot_idx}]"
            key_errors = _validate_allowed_keys(
                plot_data, ALLOWED_PLOT_KEYS, context
            )
            if key_errors:
                raise ConfigValidationError("\n".join(key_errors))
            plot_cfg = PlotConfig(
                type=plot_data["type"],
                x_var=plot_data.get("x_var"),
                y_var=plot_data.get("y_var"),
                z_metric=plot_data.get("z_metric"),
                group_by=plot_data.get("group_by"),
                color_by=plot_data.get("color_by"),
                size_by=plot_data.get("size_by"),
                title=plot_data.get("title"),
                xaxis_label=plot_data.get("xaxis_label"),
                yaxis_label=plot_data.get("yaxis_label"),
                log_x=plot_data.get("log_x", False),
                log_y=plot_data.get("log_y", False),
                xaxis_range=_parse_axis_range(plot_data, "x", context),
                yaxis_range=_parse_axis_range(plot_data, "y", context),
                colorscale=plot_data.get("colorscale", "Viridis"),
                show_error_bars=plot_data.get("show_error_bars", True),
                show_outliers=plot_data.get("show_outliers", True),
                height=plot_data.get("height"),
                width=plot_data.get("width"),
                per_variable=plot_data.get("per_variable", False),
                include_metric=plot_data.get("include_metric", True),
                row_vars=plot_data.get("row_vars"),
                col_var=plot_data.get("col_var"),
                aggregation=plot_data.get("aggregation", "mean"),
                show_missing=plot_data.get("show_missing", True),
                sort_rows_by=plot_data.get("sort_rows_by", "index"),
                sort_cols_by=plot_data.get("sort_cols_by", "index"),
                sort_ascending=plot_data.get("sort_ascending", False),
            )
            default_plots.append(plot_cfg)

    # Parse gallery (optional)
    gallery_cfg = GalleryConfig()
    if "gallery" in data and data["gallery"] is not None:
        gallery_cfg = _parse_gallery_config(data["gallery"])

    # Parse output_dir (optional)
    output_dir = None
    if "output_dir" in data and data["output_dir"] is not None:
        output_dir = _expand_path(data["output_dir"])

    return ReportingConfig(
        enabled=data.get("enabled", False),
        output_dir=output_dir,
        output_filename=data.get("output_filename", "analysis_report.html"),
        theme=theme_cfg,
        sections=sections_cfg,
        best_results=best_results_cfg,
        metrics=metrics_cfg,
        default_plots=default_plots,
        plot_defaults=plot_defaults_cfg,
        gallery=gallery_cfg,
    )


def load_report_config(config_path: Path) -> ReportingConfig:
    """
    Load standalone report configuration YAML file.

    Expected structure:
        reporting:
          enabled: true
          metrics:
            ...

    Args:
        config_path: Path to report configuration YAML file

    Returns:
        ReportingConfig instance

    Raises:
        ConfigValidationError: If configuration is invalid or missing 'reporting' section
    """
    with open(config_path, "r") as f:
        data = yaml.safe_load(f)

    if "reporting" not in data:
        raise ConfigValidationError(
            "Report config file must have 'reporting' section"
        )

    return _parse_reporting_config(data["reporting"])


# ----------------- Validation functions ----------------- #

def resolve_yaml_config(config_path: Path, machine: Optional[str] = None) -> Tuple[Dict[str, Any], List[str]]:
    """
    Validate a YAML configuration and return the merged data dict.

    Same flow as validate_yaml_config() but also returns the final merged
    dict (after machine overrides, with the machines section stripped).
    Useful for ``iops check --resolve`` and tests.

    Args:
        config_path: Path to the YAML configuration file
        machine: Machine name for config overrides (or use IOPS_MACHINE env var)

    Returns:
        Tuple of (data, errors):
            - data: Merged YAML dict (empty dict when errors are present)
            - errors: List of error messages (empty if valid)
    """
    # 1. Structural validation
    data, struct_errors = _validate_structure(config_path)
    if struct_errors:
        return {}, struct_errors

    # 2. Apply machine override if specified
    machine_name = _resolve_machine_name(machine)
    if machine_name:
        try:
            data = _apply_machine_override(data, machine_name)
        except ConfigValidationError as e:
            return {}, [str(e)]
    else:
        data.pop("machines", None)

    # Keep a copy of the merged dict before parsing consumes it
    import copy
    merged = copy.deepcopy(data)

    # 3. Try to parse into config object
    errors: List[str] = []
    config_dir = config_path.parent
    try:
        cfg = _parse_to_config(data, config_dir)
    except KeyError as e:
        return {}, [f"Missing required field: {e}"]
    except ConfigValidationError as e:
        return {}, [str(e)]
    except Exception as e:
        return {}, [f"Error parsing configuration: {e}"]

    # 4. Semantic validation
    try:
        validate_generic_config(cfg)
    except ConfigValidationError as e:
        errors.append(str(e))

    if errors:
        return {}, errors

    return merged, []


def validate_yaml_config(config_path: Path, machine: Optional[str] = None) -> List[str]:
    """
    Validate a YAML configuration file and return a list of all errors found.

    This function uses the same validation logic as load_generic_config() but
    collects errors instead of raising exceptions. It delegates to:
    1. _validate_structure() for structural validation
    2. Machine override application (if specified)
    3. _parse_to_config() for parsing
    4. validate_generic_config() for semantic validation

    Args:
        config_path: Path to the YAML configuration file
        machine: Machine name for config overrides (or use IOPS_MACHINE env var)

    Returns:
        List of error messages (empty if valid)
    """
    errors: List[str] = []

    # 1. Structural validation (file exists, valid YAML, required sections)
    data, struct_errors = _validate_structure(config_path)
    if struct_errors:
        return struct_errors

    # 2. Apply machine override if specified
    machine_name = _resolve_machine_name(machine)
    if machine_name:
        try:
            data = _apply_machine_override(data, machine_name)
        except ConfigValidationError as e:
            return [str(e)]
    else:
        data.pop("machines", None)

    # 3. Try to parse into config object
    config_dir = config_path.parent
    try:
        cfg = _parse_to_config(data, config_dir)
    except KeyError as e:
        errors.append(f"Missing required field: {e}")
        return errors
    except ConfigValidationError as e:
        errors.append(str(e))
        return errors
    except Exception as e:
        errors.append(f"Error parsing configuration: {e}")
        return errors

    # 4. Semantic validation (single source of truth)
    try:
        validate_generic_config(cfg)
    except ConfigValidationError as e:
        errors.append(str(e))

    return errors


def _is_papi_metric(cfg: GenericBenchmarkConfig, name: str) -> bool:
    """True if ``name`` can be produced by the enabled PAPI probe."""
    probes = cfg.benchmark.probes
    if not papi_active(probes) or not name.startswith("papi_"):
        return False
    regions = probes.papi.regions
    if not regions:
        return True
    return name == "papi_ranks_reported" or any(
        name.startswith(f"papi_{sanitize_name(r)}_") for r in regions
    )


def validate_generic_config(cfg: GenericBenchmarkConfig) -> None:
    """
    Validate a GenericBenchmarkConfig object.

    Raises ConfigValidationError if any validation check fails.
    """
    # ---- benchmark ----
    # A missing workdir is fine: create_workdir() creates it with
    # mkdir(parents=True) on first run. Only reject paths that exist
    # but are not directories (e.g. a regular file).
    if cfg.benchmark.workdir.exists() and not cfg.benchmark.workdir.is_dir():
        raise ConfigValidationError(
            f"benchmark.workdir exists but is not a directory: {cfg.benchmark.workdir}"
        )
    if cfg.benchmark.repetitions is not None and cfg.benchmark.repetitions < 1:
        raise ConfigValidationError("benchmark.repetitions must be >= 1")
    if cfg.benchmark.parallel < 1:
        raise ConfigValidationError("benchmark.parallel must be >= 1")

    # search_method: exhaustive, random, or bayesian
    if cfg.benchmark.search_method is not None:
        if cfg.benchmark.search_method not in ("exhaustive", "random", "bayesian", "adaptive"):
            raise ConfigValidationError(
                "benchmark.search_method must be one of: exhaustive, random, bayesian, adaptive"
            )

    # executor validation
    if cfg.benchmark.executor not in ("slurm", "local"):
        raise ConfigValidationError(
            f"benchmark.executor must be one of: slurm, local (got '{cfg.benchmark.executor}')"
        )

    # allocation config validation (SLURM single-allocation mode)
    eo = cfg.benchmark.slurm_options
    if eo and eo.allocation:
        alloc = eo.allocation

        # Validate mode
        if alloc.mode not in ("single", "per-test"):
            raise ConfigValidationError(
                f"slurm_options.allocation.mode must be 'single' or 'per-test' (got '{alloc.mode}')"
            )

        # Single-allocation mode requires slurm executor
        if alloc.mode == "single" and cfg.benchmark.executor != "slurm":
            raise ConfigValidationError(
                f"slurm_options.allocation.mode='single' requires executor='slurm'"
            )

        # When mode="single", allocation_script is required
        if alloc.mode == "single":
            if not alloc.allocation_script or not alloc.allocation_script.strip():
                raise ConfigValidationError(
                    "slurm_options.allocation.allocation_script is required when mode='single'"
                )

            # Basic sanity check: allocation_script should contain SBATCH directives
            if "#SBATCH" not in alloc.allocation_script:
                raise ConfigValidationError(
                    "slurm_options.allocation.allocation_script must contain at least one #SBATCH directive"
                )

            # test_timeout must be positive
            if alloc.test_timeout is not None and alloc.test_timeout <= 0:
                raise ConfigValidationError(
                    f"slurm_options.allocation.test_timeout must be a positive integer (got '{alloc.test_timeout}')"
                )

            # Single-allocation mode is incompatible with Bayesian optimization
            # (test sequence is predetermined, no feedback loop)
            if cfg.benchmark.search_method == "bayesian":
                raise ConfigValidationError(
                    "allocation.mode='single' is incompatible with search_method='bayesian'. "
                    "Single-allocation mode pre-generates all tests upfront, which prevents Bayesian optimization "
                    "from adapting based on results. Use mode='per-test' for Bayesian optimization."
                )

            # Single-allocation mode is incompatible with adaptive probing
            # (each step depends on the previous result, no feedback loop)
            if cfg.benchmark.search_method == "adaptive":
                raise ConfigValidationError(
                    "allocation.mode='single' is incompatible with search_method='adaptive'. "
                    "Single-allocation mode pre-generates all tests upfront, which prevents adaptive probing "
                    "from stepping based on previous results. Use mode='per-test' for adaptive search."
                )

    # sampling_interval validation (probes config)
    probes = cfg.benchmark.probes
    if probes and probes.sampling_interval is not None and probes.sampling_interval <= 0:
        raise ConfigValidationError(
            f"benchmark.probes.sampling_interval must be a positive number (got '{probes.sampling_interval}')"
        )
    # Also validate deprecated field for backwards compatibility
    if cfg.benchmark.trace_interval is not None and cfg.benchmark.trace_interval <= 0:
        raise ConfigValidationError(
            f"benchmark.trace_interval must be a positive number (got '{cfg.benchmark.trace_interval}')"
        )

    # io_paths validation (probes config)
    if probes and probes.io_sampling and not probes.io_paths:
        raise ConfigValidationError(
            "benchmark.probes.io_sampling requires benchmark.probes.io_paths.\n"
            "Name the paths whose storage should be measured, for example:\n"
            "  probes:\n"
            "    io_sampling: true\n"
            "    io_paths:\n"
            '      - "{{ execution_dir }}"\n'
            "Without them the probe would count every disk and network mount on the "
            "node, including storage the benchmark never touches, and the resulting "
            "numbers would not describe the run."
        )

    if probes and probes.io_paths is not None:
        if not isinstance(probes.io_paths, list) or not probes.io_paths:
            raise ConfigValidationError(
                "benchmark.probes.io_paths must be a non-empty list of paths "
                f"(got '{probes.io_paths}')"
            )
        for entry in probes.io_paths:
            if not isinstance(entry, str) or not entry.strip():
                raise ConfigValidationError(
                    f"benchmark.probes.io_paths entries must be non-empty strings (got '{entry}')"
                )
        if not probes.io_sampling:
            raise ConfigValidationError(
                "benchmark.probes.io_paths requires benchmark.probes.io_sampling: true"
            )

    # The PAPI probe is sourced into every script: a non-bash script would run
    # without it, so the run would silently collect no counters.
    if papi_active(probes):
        non_bash = [s.name for s in cfg.scripts if not _is_bash_compatible(s.script_template)]
        if non_bash:
            raise ConfigValidationError(
                f"benchmark.probes.papi requires bash, but script(s) {non_bash} use a "
                "non-bash shebang. The probe is sourced into each script, so no counters "
                "would be collected. Use a bash shebang (#!/bin/bash), or set "
                "benchmark.probes.papi.enabled: false to run without counters."
            )

    # random_config validation (required when search_method is "random")
    if cfg.benchmark.search_method == "random":
        rc = cfg.benchmark.random_config
        if rc is None:
            raise ConfigValidationError(
                "random_config is required when search_method is 'random'"
            )
        if rc.n_samples is not None and rc.percentage is not None:
            raise ConfigValidationError(
                "random_config: cannot specify both 'n_samples' and 'percentage'. Choose one."
            )
        if rc.n_samples is None and rc.percentage is None:
            raise ConfigValidationError(
                "random_config: must specify either 'n_samples' or 'percentage'"
            )
        if rc.n_samples is not None and rc.n_samples < 1:
            raise ConfigValidationError(
                f"random_config.n_samples must be a positive integer (got '{rc.n_samples}')"
            )
        if rc.percentage is not None and rc.percentage <= 0:
            raise ConfigValidationError(
                f"random_config.percentage must be a positive number (got '{rc.percentage}')"
            )

    # bayesian_config validation (required when search_method is "bayesian")
    if cfg.benchmark.search_method == "bayesian":
        if not SKOPT_AVAILABLE:
            raise ConfigValidationError(
                "Bayesian optimization requires the 'scikit-optimize' library.\n"
                f"Install with: {install_hint(['bayesian'])}"
            )
        bc = cfg.benchmark.bayesian_config
        if bc is None:
            raise ConfigValidationError(
                "bayesian_config is required when search_method is 'bayesian'"
            )
        if not bc.objective_metric:
            raise ConfigValidationError(
                "bayesian_config.objective_metric is required"
            )
        if bc.n_initial_points is not None and bc.n_initial_points < 1:
            raise ConfigValidationError(
                f"bayesian_config.n_initial_points must be a positive integer (got '{bc.n_initial_points}')"
            )
        if bc.n_iterations is not None and bc.n_iterations < 1:
            raise ConfigValidationError(
                f"bayesian_config.n_iterations must be a positive integer (got '{bc.n_iterations}')"
            )
        if bc.acquisition_func not in ("EI", "PI", "LCB"):
            raise ConfigValidationError(
                f"bayesian_config.acquisition_func must be one of: EI, PI, LCB (got '{bc.acquisition_func}')"
            )
        if bc.base_estimator not in ("RF", "GP", "ET", "GBRT"):
            raise ConfigValidationError(
                f"bayesian_config.base_estimator must be one of: RF, GP, ET, GBRT (got '{bc.base_estimator}')"
            )
        if bc.objective not in ("minimize", "maximize"):
            raise ConfigValidationError(
                f"bayesian_config.objective must be one of: minimize, maximize (got '{bc.objective}')"
            )

    # ---- vars ----
    if not cfg.vars:
        raise ConfigValidationError("At least one variable must be defined in 'vars'")

    # Built-in names reserved by the template rendering context
    _RESERVED_TEMPLATE_VARS = {
        "benchmark", "workdir", "log_dir", "execution_dir",
        "execution_id", "repetition", "repetitions", "os_env",
        "metadata", "command",
    }
    for name in cfg.vars:
        if name in _RESERVED_TEMPLATE_VARS:
            raise ConfigValidationError(
                f"var '{name}' conflicts with a built-in template variable. "
                f"Reserved names: {sorted(_RESERVED_TEMPLATE_VARS)}"
            )

    if "papi" in cfg.vars and papi_section_present(cfg.benchmark.probes):
        # {{ papi.env }} exists whenever the section is present, enabled or not.
        raise ConfigValidationError(
            "var 'papi' conflicts with the {{ papi.env }} template variable provided by "
            "benchmark.probes.papi. Rename the variable or remove the probes.papi section."
        )

    valid_var_types = ("int", "float", "str", "bool", "list")
    for name, v in cfg.vars.items():
        # Validate var type
        if v.type not in valid_var_types:
            raise ConfigValidationError(
                f"var '{name}' has invalid type '{v.type}'. Must be one of: {valid_var_types}"
            )

        _declared_kinds = [
            kind for kind, value in (
                ("sweep", v.sweep), ("expr", v.expr),
                ("adaptive", v.adaptive), ("escalate", v.escalate),
            ) if value is not None
        ]
        if not _declared_kinds:
            raise ConfigValidationError(
                f"var '{name}' must define one of 'sweep', 'expr', 'adaptive', or 'escalate'"
            )
        if len(_declared_kinds) > 1:
            raise ConfigValidationError(
                f"var '{name}' should use only one of 'sweep', 'expr', 'adaptive', or "
                f"'escalate' types; more than one type is not possible "
                f"(got {_declared_kinds})"
            )

        if v.sweep:
            if v.sweep.mode == "range":
                if (
                    v.sweep.start is None
                    or v.sweep.end is None
                    or v.sweep.step is None
                ):
                    raise ConfigValidationError(
                        f"var '{name}' with mode 'range' must have start, end, and step"
                    )
                if v.sweep.step == 0:
                    raise ConfigValidationError(
                        f"var '{name}' with mode 'range' cannot have step=0"
                    )
            elif v.sweep.mode == "list":
                if not v.sweep.values:
                    raise ConfigValidationError(
                        f"var '{name}' with mode 'list' must have non-empty 'values'"
                    )
            else:
                raise ConfigValidationError(
                    f"var '{name}' has invalid sweep.mode='{v.sweep.mode}'"
                )

        if v.adaptive:
            # Required fields
            if v.adaptive.initial is None:
                raise ConfigValidationError(
                    f"var '{name}' adaptive: 'initial' is required"
                )
            if not v.adaptive.stop_when:
                raise ConfigValidationError(
                    f"var '{name}' adaptive: 'stop_when' is required"
                )

            # Exactly one of factor, increment, step_expr must be set
            step_methods = [
                v.adaptive.factor is not None,
                v.adaptive.increment is not None,
                v.adaptive.step_expr is not None,
            ]
            if sum(step_methods) != 1:
                raise ConfigValidationError(
                    f"var '{name}' adaptive: exactly one of 'factor', 'increment', or 'step_expr' must be set"
                )

            # factor must not be 0
            if v.adaptive.factor is not None and v.adaptive.factor == 0:
                raise ConfigValidationError(
                    f"var '{name}' adaptive: 'factor' must not be 0"
                )

            # Direction consistency checks
            if v.adaptive.direction not in ("ascending", "descending"):
                raise ConfigValidationError(
                    f"var '{name}' adaptive: 'direction' must be 'ascending' or 'descending' "
                    f"(got '{v.adaptive.direction}')"
                )

            if v.adaptive.direction == "ascending":
                if v.adaptive.factor is not None and v.adaptive.factor <= 1:
                    raise ConfigValidationError(
                        f"var '{name}' adaptive: 'factor' must be > 1 for ascending direction "
                        f"(got {v.adaptive.factor})"
                    )
                if v.adaptive.increment is not None and v.adaptive.increment <= 0:
                    raise ConfigValidationError(
                        f"var '{name}' adaptive: 'increment' must be > 0 for ascending direction "
                        f"(got {v.adaptive.increment})"
                    )
            elif v.adaptive.direction == "descending":
                if v.adaptive.factor is not None and v.adaptive.factor >= 1:
                    raise ConfigValidationError(
                        f"var '{name}' adaptive: 'factor' must be < 1 for descending direction "
                        f"(got {v.adaptive.factor})"
                    )
                if v.adaptive.increment is not None and v.adaptive.increment >= 0:
                    raise ConfigValidationError(
                        f"var '{name}' adaptive: 'increment' must be < 0 for descending direction "
                        f"(got {v.adaptive.increment})"
                    )

            # max_iterations must be positive
            if v.adaptive.max_iterations is not None and v.adaptive.max_iterations < 1:
                raise ConfigValidationError(
                    f"var '{name}' adaptive: 'max_iterations' must be a positive integer "
                    f"(got {v.adaptive.max_iterations})"
                )

            # Variable type must be numeric when using factor or increment
            if v.adaptive.factor is not None or v.adaptive.increment is not None:
                if v.type not in ("int", "float"):
                    raise ConfigValidationError(
                        f"var '{name}' adaptive: variable type must be 'int' or 'float' "
                        f"when using 'factor' or 'increment' (got '{v.type}')"
                    )

            # Validate Jinja2 syntax in stop_when
            ok, err = _validate_jinja_template(v.adaptive.stop_when, f"vars['{name}'].adaptive.stop_when")
            if not ok:
                raise ConfigValidationError(err)

            # Validate Jinja2 syntax in step_expr (if present)
            if v.adaptive.step_expr:
                ok, err = _validate_jinja_template(v.adaptive.step_expr, f"vars['{name}'].adaptive.step_expr")
                if not ok:
                    raise ConfigValidationError(err)

                _validate_step_expr_range(name, v.adaptive)

        # Validate conditional variable fields (when and default)
        if v.when is not None:
            if v.sweep is None:
                raise ConfigValidationError(
                    f"var '{name}' has 'when' but no 'sweep' - 'when' is only valid for swept variables"
                )
            if v.expr is not None:
                raise ConfigValidationError(
                    f"var '{name}' cannot have both 'when' and 'expr'"
                )
            if v.default is None:
                raise ConfigValidationError(
                    f"var '{name}' has 'when' but no 'default' - 'default' is required when 'when' is specified"
                )
            # Validate Jinja2 syntax in when expression
            ok, err = _validate_jinja_template(v.when, f"vars['{name}'].when")
            if not ok:
                raise ConfigValidationError(err)

        if v.default is not None and v.when is None:
            raise ConfigValidationError(
                f"var '{name}' has 'default' but no 'when' - 'default' is only used with conditional variables"
            )

        # Validate Jinja2 syntax in expr (if present)
        if v.expr:
            ok, err = _validate_jinja_template(v.expr, f"vars['{name}'].expr")
            if not ok:
                raise ConfigValidationError(err)

    # ---- adaptive variable constraints ----
    adaptive_var_names = [name for name, v in cfg.vars.items() if v.adaptive is not None]
    if len(adaptive_var_names) > 1:
        raise ConfigValidationError(
            f"Only one adaptive variable is supported per config, "
            f"but found {len(adaptive_var_names)}: {adaptive_var_names}"
        )

    for aname in adaptive_var_names:
        if cfg.benchmark.exhaustive_vars and aname in cfg.benchmark.exhaustive_vars:
            raise ConfigValidationError(
                f"Adaptive variable '{aname}' cannot be listed in 'exhaustive_vars'"
            )
        if cfg.benchmark.cache_exclude_vars and aname in cfg.benchmark.cache_exclude_vars:
            raise ConfigValidationError(
                f"Adaptive variable '{aname}' cannot be listed in 'cache_exclude_vars'"
            )

    for aname in adaptive_var_names:
        for vname, v in cfg.vars.items():
            if v.when and re.search(rf'\b{re.escape(aname)}\b', v.when):
                raise ConfigValidationError(
                    f"Conditional variable '{vname}' has 'when' expression that references "
                    f"adaptive variable '{aname}'. Adaptive variables are not available "
                    f"during matrix generation when 'when' conditions are evaluated. "
                    f"Use only swept variables in 'when' expressions."
                )

    if adaptive_var_names and cfg.benchmark.search_method != "adaptive":
        raise ConfigValidationError(
            f"Config has adaptive variable '{adaptive_var_names[0]}', "
            f"but benchmark.search_method is '{cfg.benchmark.search_method}'. "
            f"Set benchmark.search_method to 'adaptive' to use adaptive variables."
        )

    if cfg.benchmark.search_method == "adaptive" and not adaptive_var_names:
        raise ConfigValidationError(
            "benchmark.search_method is 'adaptive' but no variable has an 'adaptive' configuration. "
            "Define an adaptive variable or change the search_method."
        )

    # ---- escalating variable constraints ----
    escalate_var_names = [name for name, v in cfg.vars.items() if v.escalate is not None]
    if len(escalate_var_names) > 1:
        raise ConfigValidationError(
            f"Only one escalating variable is supported per config, "
            f"but found {len(escalate_var_names)}: {escalate_var_names}"
        )

    if escalate_var_names and not adaptive_var_names:
        raise ConfigValidationError(
            f"Escalating variable '{escalate_var_names[0]}' requires an adaptive variable. "
            f"'escalate' extends an adaptive probe: when the probe would stop, the "
            f"escalating variable advances instead. Define a variable with 'adaptive', "
            f"or use a plain 'sweep' if you want every value tested."
        )

    for ename in escalate_var_names:
        escalate = cfg.vars[ename].escalate
        if not escalate.values:
            raise ConfigValidationError(
                f"var '{ename}' escalate: 'values' is required and must be a non-empty list"
            )
        if cfg.benchmark.exhaustive_vars and ename in cfg.benchmark.exhaustive_vars:
            raise ConfigValidationError(
                f"Escalating variable '{ename}' cannot be listed in 'exhaustive_vars'"
            )
        if cfg.benchmark.cache_exclude_vars and ename in cfg.benchmark.cache_exclude_vars:
            raise ConfigValidationError(
                f"Escalating variable '{ename}' cannot be listed in 'cache_exclude_vars'"
            )
        for vname, v in cfg.vars.items():
            if v.when and re.search(rf'\b{re.escape(ename)}\b', v.when):
                raise ConfigValidationError(
                    f"Conditional variable '{vname}' has 'when' expression that references "
                    f"escalating variable '{ename}'. Escalating variables are not available "
                    f"during matrix generation when 'when' conditions are evaluated. "
                    f"Use only swept variables in 'when' expressions."
                )

    # ---- variable reference lists ----
    def validate_var_list(field_name: str, var_list) -> None:
        if var_list is None:
            return
        invalid_vars = [v for v in var_list if v not in cfg.vars]
        if invalid_vars:
            raise ConfigValidationError(
                f"benchmark.{field_name} contains undefined variables: {invalid_vars}. "
                f"Available variables: {sorted(cfg.vars.keys())}"
            )

    validate_var_list("cache_exclude_vars", cfg.benchmark.cache_exclude_vars)
    validate_var_list("exhaustive_vars", cfg.benchmark.exhaustive_vars)

    # ---- constraints ----
    for idx, constraint in enumerate(cfg.constraints):
        if not constraint.rule or not constraint.rule.strip():
            raise ConfigValidationError(
                f"constraints[{idx}] ('{constraint.name}') must have a non-empty 'rule'"
            )
        if constraint.violation_policy not in ("skip", "error", "warn"):
            raise ConfigValidationError(
                f"constraints[{idx}].violation_policy must be 'skip', 'error', or 'warn' "
                f"(got '{constraint.violation_policy}')"
            )

    # ---- hooks ----
    _validate_hooks(cfg)

    # ---- command ----
    # Validate Jinja2 syntax first: it produces a curated message for
    # non-string values, which .strip() would crash on
    ok, err = _validate_jinja_template(cfg.command.template, "command.template")
    if not ok:
        raise ConfigValidationError(err)

    if cfg.command.template is None or not str(cfg.command.template).strip():
        raise ConfigValidationError("command.template must not be empty")

    # ---- scripts ----
    if not cfg.scripts:
        raise ConfigValidationError("At least one script must be defined in 'scripts'")

    for s in cfg.scripts:
        # Validate Jinja2 syntax first: it produces a curated message for
        # non-string values, which .strip() would crash on
        ok, err = _validate_jinja_template(s.script_template, f"scripts['{s.name}'].script_template")
        if not ok:
            raise ConfigValidationError(err)

        if s.script_template is None or not str(s.script_template).strip():
            raise ConfigValidationError(
                f"script '{s.name}' must have a non-empty script_template"
            )

        # post is OPTIONAL – only validate if present
        if s.post is not None:
            if not s.post.script or not s.post.script.strip():
                raise ConfigValidationError(
                    f"script '{s.name}' has a 'post' block but empty 'script'"
                )
        # parser is OPTIONAL – only validate if present
        if s.parser is not None:
            if not s.parser.file or not str(s.parser.file).strip():
                raise ConfigValidationError(
                    f"script '{s.name}' parser.file must not be empty"
                )

            if s.parser.parser_script is None or not s.parser.parser_script.strip():
                raise ConfigValidationError(
                    f"script '{s.name}' parser.parser_script must not be empty"
                )

            ok, err = validate_parser_script(s.parser.parser_script)
            if not ok:
                raise ConfigValidationError(
                    f"script '{s.name}' has invalid parser_script:\n{err}"
                )

            if not s.parser.metrics:
                raise ConfigValidationError(
                    f"script '{s.name}' parser.metrics must be non-empty "
                    f"(positional mapping requires metric names)"
                )

            # Metric names must not conflict with stop_when built-in context
            _RESERVED_STOP_WHEN_VARS = {
                "exit_code", "status", "metrics",
                "execution_time", "previous", "iteration",
            }
            for metric in s.parser.metrics:
                if metric.name in _RESERVED_STOP_WHEN_VARS:
                    raise ConfigValidationError(
                        f"script '{s.name}' parser metric '{metric.name}' conflicts with "
                        f"a built-in stop_when variable. "
                        f"Reserved names: {sorted(_RESERVED_STOP_WHEN_VARS)}"
                    )

        # inputs validation (optional)
        if s.inputs:
            seen_names: Set[str] = set()
            for in_idx, inp in enumerate(s.inputs):
                ctx_prefix = f"script '{s.name}' inputs[{in_idx}]"
                if not inp.name or not str(inp.name).strip():
                    raise ConfigValidationError(f"{ctx_prefix} must have a non-empty 'name'")
                if inp.name in seen_names:
                    raise ConfigValidationError(
                        f"script '{s.name}' has duplicate input name '{inp.name}'"
                    )
                seen_names.add(inp.name)

                # Name must be a valid identifier so {{ inputs.<name>.path }} resolves
                if not inp.name.isidentifier():
                    raise ConfigValidationError(
                        f"{ctx_prefix} name '{inp.name}' is not a valid identifier "
                        f"(letters, digits, underscores; must not start with a digit)"
                    )

                if inp.template is None or not str(inp.template).strip():
                    raise ConfigValidationError(
                        f"{ctx_prefix} ('{inp.name}') has empty content; "
                        f"provide non-empty 'template' or a 'file' that is not empty"
                    )

                # Validate Jinja2 syntax in template body and (optional) path
                ok, err = _validate_jinja_template(
                    inp.template, f"scripts['{s.name}'].inputs['{inp.name}'].template"
                )
                if not ok:
                    raise ConfigValidationError(err)

                if inp.path is None or not str(inp.path).strip():
                    raise ConfigValidationError(
                        f"{ctx_prefix} ('{inp.name}') must specify a non-empty 'path' "
                        f"(e.g. \"{{{{ execution_dir }}}}/{inp.name}.conf\")"
                    )
                ok, err = _validate_jinja_template(
                    inp.path, f"scripts['{s.name}'].inputs['{inp.name}'].path"
                )
                if not ok:
                    raise ConfigValidationError(err)

                if inp.mode is not None:
                    # Accept "0644" / "644" / "0o644" — must be parseable as octal
                    mode_str = str(inp.mode).strip()
                    try:
                        int(mode_str, 8)
                    except ValueError:
                        raise ConfigValidationError(
                            f"{ctx_prefix} ('{inp.name}') has invalid mode '{inp.mode}'; "
                            f"expected octal string like '0644'"
                        )

    # ---- output ----
    sink = cfg.output.sink

    if sink.type not in ("csv", "parquet", "sqlite"):
        raise ConfigValidationError("output.sink.type must be one of: csv, parquet, sqlite")

    if sink.type == "parquet" and not PYARROW_AVAILABLE:
        raise ConfigValidationError(
            "pyarrow is required for parquet output. "
            "Install it with: pip install pyarrow\n"
            f"Or install iops with parquet support: {install_hint(['parquet'])}"
        )

    # Validate that requested fields exist in config (static check)
    if sink.exclude:
        _validate_output_field_list(cfg, sink.exclude, "output.sink.exclude")

        # Check for protected fields that cannot be explicitly excluded
        # (wildcards like "execution.*" are allowed - runtime will protect the fields)
        protected = {"execution.execution_id", "execution.repetition"}
        for selector in sink.exclude:
            sel = selector.strip()
            if sel in protected:
                raise ConfigValidationError(
                    f"output.sink.exclude cannot contain '{sel}' - "
                    f"execution_id and repetition are required for identifying results"
                )

    if sink.type == "sqlite":
        if not sink.table or not str(sink.table).strip():
            raise ConfigValidationError("output.sink.table must not be empty when type=sqlite")

    # ---- report_vars validation ----
    if cfg.benchmark.report_vars:
        invalid_vars = [v for v in cfg.benchmark.report_vars if v not in cfg.vars]
        if invalid_vars:
            raise ConfigValidationError(
                f"benchmark.report_vars contains undefined variables: {invalid_vars}. "
                f"Available variables: {sorted(cfg.vars.keys())}"
            )

    # ---- gallery caption_vars validation ----
    if cfg.reporting and cfg.reporting.gallery and cfg.reporting.gallery.caption_vars:
        invalid_vars = [v for v in cfg.reporting.gallery.caption_vars if v not in cfg.vars]
        if invalid_vars:
            raise ConfigValidationError(
                f"reporting.gallery.caption_vars contains undefined variables: {invalid_vars}. "
                f"Available variables: {sorted(cfg.vars.keys())}"
            )

    # ---- bayesian_config validation ----
    if cfg.benchmark.bayesian_config and cfg.benchmark.bayesian_config.objective_metric:
        # Collect all valid metric names from scripts' parser sections
        valid_metrics = set()
        for script in cfg.scripts:
            if script.parser and script.parser.metrics:
                for metric in script.parser.metrics:
                    valid_metrics.add(metric.name)

        objective_metric = cfg.benchmark.bayesian_config.objective_metric
        if objective_metric not in valid_metrics and not _is_papi_metric(cfg, objective_metric):
            raise ConfigValidationError(
                f"bayesian_config.objective_metric '{objective_metric}' is not a valid metric. "
                f"Available metrics from parser: {sorted(valid_metrics)}"
            )
