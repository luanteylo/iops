# iops/config/models.py

"""Configuration data models for IOPS benchmark definitions."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Literal
from dataclasses import dataclass, field
from pathlib import Path


class ConfigValidationError(Exception):
    """Raised when configuration validation fails."""
    pass


# ----------------- Core blocks ----------------- #

@dataclass
class AllocationConfig:
    """
    Configuration for SLURM single-allocation mode.

    In single-allocation mode, all tests run within ONE SLURM allocation instead of
    submitting individual jobs per test. This reduces job submission overhead and is
    useful for HPC systems with job limits or queue wait times.

    The user provides SBATCH directives and setup code in `allocation_script`. IOPS will:
    - Add shebang if not provided
    - Add job-name, output, and error directives
    - Generate an execution script that runs all tests sequentially

    Allocation Modes:
        - "per-test" (default): Each test is submitted as a separate SLURM job
        - "single": Pre-generates an execution script that runs all tests sequentially
          within a single allocation, reducing per-test overhead from ~5-30s to ~100ms

    Attributes:
        mode: Allocation mode - "single" or "per-test" (default)
        allocation_script: SBATCH directives + setup code (required when mode="single")
        test_timeout: Per-test timeout in seconds for single-allocation mode (default: 3600)

    Example (single-allocation mode):
        slurm_options:
          allocation:
            mode: "single"
            test_timeout: 300  # 5 minutes per test
            allocation_script: |
              #SBATCH --nodes=8
              #SBATCH --time=02:00:00
              #SBATCH --partition=compute
              #SBATCH --exclusive

              module purge
              module load mpi/openmpi/4.0.1

              # Any setup that runs once before all tests

    In single-allocation mode:
    - allocation_script contains SBATCH directives AND setup (modules, env vars)
    - script_template contains the srun command with Jinja2 variables
    - User controls srun directly in script_template (no automatic MPI wrapping)
    """
    mode: str = "per-test"  # "single" or "per-test"
    allocation_script: Optional[str] = None
    test_timeout: int = 3600  # Per-test timeout in seconds for single-allocation mode


@dataclass
class SlurmOptionsConfig:
    """
    SLURM executor configuration options.

    Override commands used for job management, configure polling, or enable single-allocation mode.
    Commands are templates that support {job_id} placeholder for dynamic substitution.
    This is useful when running on systems with command wrappers or custom SLURM installations.

    Example with default SLURM commands:
        slurm_options:
          commands:
            submit: "sbatch"                                      # Default submit (per-script override)
            status: "squeue -j {job_id} --noheader --format=%T"  # Job status query
            info: "scontrol show job {job_id}"                   # Job information
            cancel: "scancel {job_id}"                           # Job cancellation
          poll_interval: 30                                       # Status check interval (seconds)

    Example with wrapper and custom flags:
        slurm_options:
          commands:
            submit: "lrms-wrapper sbatch"
            status: "lrms-wrapper -r {job_id} --custom-format"   # Custom flags
            info: "lrms-wrapper info {job_id}"
            cancel: "lrms-wrapper kill {job_id}"
          poll_interval: 10                                       # Check status every 10 seconds

    Example with single-allocation mode:
        slurm_options:
          allocation:
            mode: "single"
            test_timeout: 300
            allocation_script: |
              #SBATCH --nodes=8
              #SBATCH --time=02:00:00
              #SBATCH --partition=batch
              #SBATCH --account=myaccount

              module purge
              module load mpi/openmpi/4.0.1

    Placeholders:
        {job_id} - Replaced with the SLURM job ID at runtime

    Note: The submit command specified here is a default. Individual scripts can override
    it by specifying their own submit command in scripts[].submit.
    """
    commands: Optional[Dict[str, str]] = None
    poll_interval: Optional[int] = None  # Polling interval in seconds for SLURM job status checks
    allocation: Optional[AllocationConfig] = None  # Single-allocation mode configuration


@dataclass
class RandomSamplingConfig:
    """
    Configuration for random sampling search method.

    Must specify exactly one of n_samples or percentage.

    Attributes:
        n_samples: Explicit number of samples to take from parameter space
        percentage: Fraction of parameter space to sample (0.0-1.0)
        fallback_to_exhaustive: If True and n_samples >= total space, use exhaustive search
    """
    n_samples: Optional[int] = None
    percentage: Optional[float] = None
    fallback_to_exhaustive: bool = True


@dataclass
class BayesianConfig:
    """
    Configuration for Bayesian optimization search method.

    Bayesian optimization uses a surrogate model to guide the search toward
    optimal parameter configurations based on previous results.

    Default values are based on empirical testing across multiple seeds and
    iteration counts. With 20 iterations (~7% of search space), Bayesian
    optimization achieves ~90% of optimal vs ~79% for random search.

    Attributes:
        n_initial_points: Number of random initial samples before optimization starts.
            Default: 5 (provides enough initial exploration before guided search)
        n_iterations: Total number of parameter configurations to evaluate.
            Default: 20 (sufficient for most search spaces)
        acquisition_func: Acquisition function to select next point:
            - "EI": Expected Improvement (default) - balanced exploration/exploitation
            - "PI": Probability of Improvement - more exploitative
            - "LCB": Lower Confidence Bound - configurable via kappa
        base_estimator: Surrogate model type:
            - "RF": Random Forest (default) - most consistent results, lower variance
            - "GP": Gaussian Process - best for continuous, struggles with categorical
            - "ET": Extra Trees - similar to RF, slightly higher variance
            - "GBRT": Gradient Boosted Regression Trees
        xi: Exploration-exploitation trade-off for EI/PI.
            Default: 0.01 (good balance, not too greedy)
        kappa: Exploration parameter for LCB (default: 1.96)
            Higher values favor exploration
        objective: Optimization direction - "minimize" or "maximize" (default: "minimize")
        objective_metric: Metric name to optimize (required)
        fallback_to_exhaustive: If True and n_iterations >= total space, use exhaustive search.
            Default: True
        early_stop_on_convergence: If True, stop when optimizer converges instead of
            falling back to random sampling. Default: False (better final results without
            early stopping; use convergence_patience and xi_boost_factor if enabled)
        convergence_patience: Number of consecutive convergence events before early stopping.
            When convergence is detected, xi is boosted to encourage exploration.
            Default: 3 (only used when early_stop_on_convergence is True)
        xi_boost_factor: Multiplier for xi when convergence is detected.
            Default: 5.0 (helps escape local optima when stuck)
        max_retries: Number of times per iteration to re-ask the optimizer when its
            suggestion maps to an already-visited point before giving up and
            sampling randomly from the unvisited points. Each retry refits the
            surrogate, so high values are expensive late in a large budget where
            most suggestions collide. Default: 10.
    """
    n_initial_points: int = 5
    n_iterations: int = 20
    acquisition_func: Literal["EI", "PI", "LCB"] = "EI"
    base_estimator: Literal["RF", "GP", "ET", "GBRT"] = "RF"
    xi: float = 0.01
    kappa: float = 1.96
    objective: Literal["minimize", "maximize"] = "minimize"
    objective_metric: Optional[str] = None
    fallback_to_exhaustive: bool = True
    early_stop_on_convergence: bool = False
    convergence_patience: int = 3
    xi_boost_factor: float = 5.0
    max_retries: int = 10


@dataclass
class PapiProbeConfig:
    """
    Configuration for the opt-in PAPI hardware-counter probe (``probes.papi``).

    Attributes:
        events: PAPI events to count (one per entry; joined into PAPI_EVENTS).
        enabled: Set to false to keep the section but turn the probe off.
        env: Extra environment variables exported to the run (e.g. KOKKOS_TOOLS_LIBS).
        regions: Only report these regions (default: every region found).
        aggregate: How per-rank values are combined: sum, mean, max or min.
        event_names: Short metric name for each entry of ``events`` (same order), or
            None to derive the name from the PAPI event. Empty when built in code
            without names.
    """
    events: List[str]
    enabled: bool = True
    env: Dict[str, str] = field(default_factory=dict)
    regions: Optional[List[str]] = None
    aggregate: Literal["sum", "mean", "max", "min"] = "sum"
    event_names: List[Optional[str]] = field(default_factory=list)


@dataclass
class ProbesConfig:
    """
    Configuration for IOPS probes (system monitoring and execution tracking).

    Probes are optional features that collect additional information during execution.
    All probes are enabled by default except resource_sampling which requires explicit opt-in.

    Attributes:
        system_snapshot: Collect system info (hostname, CPU, memory, etc.) from compute nodes.
            Corresponds to deprecated field: collect_system_info
        execution_index: Write execution metadata files for 'iops find' command.
            Corresponds to deprecated field: track_executions
        resource_sampling: Enable resource tracing (CPU/memory sampling during execution).
            Corresponds to deprecated field: trace_resources
        gpu_sampling: Enable GPU metrics sampling during execution (power, utilization,
            temperature, memory, clocks). Currently supports NVIDIA GPUs via nvidia-smi,
            designed for future extension to other vendors.
        io_sampling: Enable I/O sampling during execution (bytes and operations read and
            written). Reads block device counters from /proc/diskstats and NFS client
            counters from /proc/self/mountstats, reporting each source separately so a
            study comparing storage backends can tell them apart.
        io_paths: Paths whose storage should be monitored, e.g. ["{{ execution_dir }}",
            "/scratch/data"]. Each path is resolved on the compute node to the filesystem
            holding it, and only that filesystem's counters are recorded. Without this,
            every block device and NFS mount on the node is counted, which mixes the
            benchmark's traffic with everything else the node is doing. Values are Jinja2
            templates rendered per execution.
        sampling_interval: Sampling interval in seconds for resource tracing and GPU sampling.
            Corresponds to deprecated field: trace_interval
        versions: Optional mapping of component name to a shell command that prints its
            version (e.g., {"app": "myapp --version"}). Captured once per execution into
            __iops_versions.json. This is metadata, not a measured metric. The report
            renders a version table and warns when a component's version differs across
            executions (catches cache-mixing of results from different software versions).
    """
    system_snapshot: bool = True      # Was: collect_system_info
    execution_index: bool = True      # Was: track_executions
    resource_sampling: bool = False   # Was: trace_resources
    gpu_sampling: bool = False        # GPU metrics (power, utilization, temperature, etc.)
    io_sampling: bool = False         # I/O volume and operations (block devices and NFS)
    io_paths: Optional[List[str]] = None  # Restrict I/O sampling to the storage behind these paths
    sampling_interval: float = 1.0    # Was: trace_interval
    versions: Optional[Dict[str, str]] = None  # name -> shell command capturing a software/library version
    papi: Optional[PapiProbeConfig] = None     # PAPI hardware counters (opt-in)


def papi_section_present(probes: Optional[ProbesConfig]) -> bool:
    """True when a ``probes.papi`` section is configured, enabled or not."""
    return isinstance(getattr(probes, "papi", None), PapiProbeConfig)


def papi_active(probes: Optional[ProbesConfig]) -> bool:
    """True when the PAPI probe is configured and enabled."""
    papi = getattr(probes, "papi", None)
    return isinstance(papi, PapiProbeConfig) and papi.enabled is True


@dataclass
class BenchmarkConfig:
    name: str
    description: Optional[str]
    workdir: Path
    repetitions: Optional[int] = 1        # global default (can be ignored if rounds have their own)
    cache_file: Optional[Path] = None
    search_method: Optional[str] = None  # e.g., "greedy", "exhaustive", etc.
    executor: Optional[str] = "slurm"  # e.g., "local", "slurm", etc.
    slurm_options: Optional[SlurmOptionsConfig] = None  # SLURM-specific configuration (commands, polling, allocation)
    random_seed: Optional[int] = None  # seed for any random operations
    cache_exclude_vars: Optional[List[str]] = None  # variables to exclude from cache hash
    exhaustive_vars: Optional[List[str]] = None  # variables to exhaustively test for each search point
    max_core_hours: Optional[float] = None  # Budget limit in core-hours
    cores_expr: Optional[str] = None  # Jinja expression to compute cores (e.g., "{{ nodes * ppn }}")
    estimated_time_seconds: Optional[float] = None  # Estimated execution time per test (for dry-run)
    report_vars: Optional[List[str]] = None  # Variables to include in analysis reports (default: all numeric swept vars)
    bayesian_config: Optional[BayesianConfig] = None  # Bayesian optimization configuration
    random_config: Optional[RandomSamplingConfig] = None  # Random sampling configuration
    probes: Optional[ProbesConfig] = None  # Probe configuration (new nested format)
    # Deprecated fields (use probes.* instead) - will be removed in 3.7.0
    collect_system_info: bool = True  # DEPRECATED: use probes.system_snapshot
    track_executions: bool = True  # DEPRECATED: use probes.execution_index
    create_folders_upfront: bool = False  # Create all exec folders at start (enables SKIPPED status visibility)
    trace_resources: bool = False  # DEPRECATED: use probes.resource_sampling
    trace_interval: float = 1.0  # DEPRECATED: use probes.sampling_interval
    parallel: int = 1  # Max concurrent test executions (1 = sequential)


@dataclass
class SweepConfig:
    mode: Literal["range", "list"]
    # range
    start: Optional[int] = None
    end: Optional[int] = None
    step: Optional[int] = None
    # list
    values: Optional[List[Any]] = None


@dataclass
class AdaptiveConfig:
    """
    Configuration for adaptive (probing) variable search.

    Adaptive variables start at an initial value and progress in one direction
    until a stop condition is met. Exactly one of factor, increment, or step_expr
    must be provided to define how the value progresses.

    Attributes:
        initial: Starting value (required)
        factor: Multiplicative step (next = previous * factor)
        increment: Additive step (next = previous + increment)
        step_expr: Jinja2 expression for custom progression (context: previous, iteration)
        stop_when: Expression evaluated after each execution (required)
        max_iterations: Safety limit, None means no limit
        direction: "ascending" (default) or "descending", controls progression order
    """
    initial: Any = None
    factor: Optional[float] = None
    increment: Optional[float] = None
    step_expr: Optional[str] = None
    stop_when: Optional[str] = None
    max_iterations: Optional[int] = None
    direction: str = "ascending"

@dataclass
class EscalateConfig:
    """
    Configuration for an escalating variable, used with an adaptive variable.

    An adaptive variable on its own finishes its probe as soon as stop_when
    triggers. Pairing it with an escalating variable turns that into a
    staircase search: when the probe would stop, the escalating variable
    advances to its next value and the same adaptive value is retested. The
    probe finishes only once the escalation values run out.

    This finds the frontier between the two variables. With problem_size
    adaptive and number_of_blocks escalating over [1, 4, 16], the search
    reports the smallest block count each problem size needs, equivalently
    the largest problem size each block count can handle.

    The search never goes back to an earlier escalation value, so it assumes
    that a value which fails at one adaptive value also fails at every later
    one.

    Attributes:
        values: Ordered values to escalate through (required, non-empty)
    """
    values: List[Any] = field(default_factory=list)


@dataclass
class VarConfig:
    type: str                 # "int", "float", "str", etc.
    sweep: Optional[SweepConfig] = None
    adaptive: Optional[AdaptiveConfig] = None
    escalate: Optional[EscalateConfig] = None
    expr: Optional[str] = None  # for derived vars
    when: Optional[str] = None  # condition for conditional variables
    default: Optional[Any] = None  # value when condition is false


@dataclass
class ConstraintConfig:
    """A validation constraint on parameter combinations."""
    name: str                                                   # Unique constraint identifier
    rule: str                                                   # Python expression returning bool
    violation_policy: Literal["skip", "error", "warn"] = "skip"  # Action on violation
    description: Optional[str] = None                           # Human-readable description


@dataclass
class HookThreshold:
    """
    A trigger point for a hook: an absolute count or a percentage.

    Written in YAML as an integer (``5``) or as a string ending in ``%``
    (``"25%"``). The meaning of the number depends on the event: for
    ``progress`` a percentage is relative to the total number of tests, for
    ``failures`` it is the failure rate among tests that ran.
    """
    value: float
    percent: bool = False

    def __str__(self) -> str:
        number = int(self.value) if float(self.value).is_integer() else self.value
        return f"{number}%" if self.percent else str(number)


@dataclass
class HookConfig:
    """
    A user command run by IOPS when a run event happens.

    Hooks run on the host running IOPS (not inside the benchmark jobs), in the
    background, and never affect the benchmark: a failing or slow hook is
    logged and the run continues.

    Attributes:
        name: Unique identifier, used in logs and in ``iops hooks test``.
        event: One of HOOK_EVENTS.
        command: Shell command, rendered with Jinja2 against the hook context.
        at: One-shot thresholds, each fired once when first reached.
        every: Repeating threshold, fired at every multiple of its value.
        when: Run outcomes that fire a ``finish`` hook (default: all).
        min_tests: For percentage ``failures`` thresholds, the number of tests
            that must have run before the rate is considered.
        timeout: Seconds before the command is killed.
    """
    name: str
    event: str
    command: str
    at: List[HookThreshold] = field(default_factory=list)
    every: Optional[HookThreshold] = None
    when: Optional[List[str]] = None
    min_tests: int = 10
    timeout: float = 60.0


HOOK_EVENTS = ("start", "progress", "failures", "consecutive_failures", "finish")
HOOK_OUTCOMES = ("completed", "interrupted", "budget_exceeded", "fail_fast", "missing_results", "crashed")


@dataclass
class CommandConfig:
    template: str
    labels: Dict[str, Any]
    env: Dict[str, str]


@dataclass
class PostConfig:
    # whole `post` block is optional;
    # if present, `script` can be empty (your choice)
    script: Optional[str] = None


@dataclass
class MetricConfig:
    name: str
    path: Optional[str] = None  # e.g. JSON path, optional if parser_script handles it


@dataclass
class ParserConfig:
    file: str
    metrics: List[MetricConfig]
    # parser_script is optional
    parser_script: Optional[str] = None


@dataclass
class InputFileConfig:
    """
    Declarative input file generated before script execution.

    Inputs are rendered with the same Jinja2 context as scripts (vars, os_env,
    execution_id, repetition, etc.) and written to disk at test preparation
    time, so the file is always present for debugging even if the script
    aborts. The rendered path is exposed in script templates and the command
    via ``{{ inputs.<name>.path }}``.

    Exactly one of ``template`` (inline content) or ``file`` (path to a
    template file relative to the YAML, resolved via the same mechanism as
    ``script_template``) must be provided.

    Attributes:
        name: Logical identifier, used in ``{{ inputs.<name>.path }}`` references.
        template: Inline file content (Jinja2-rendered). Mutually exclusive with ``file``.
        file: Path to an external template file. Mutually exclusive with ``template``.
        path: Destination path on disk (Jinja2-rendered). Required.
        mode: Optional octal string (e.g. ``"0644"``) applied with chmod after write.
    """
    name: str
    template: Optional[str] = None
    file: Optional[str] = None
    path: Optional[str] = None  # required at config time; Optional here only because dataclass parsing happens before validation
    mode: Optional[str] = None


@dataclass
class ScriptConfig:
    name: str
    script_template: str
    post: Optional[PostConfig] = None      # optional
    parser: Optional[ParserConfig] = None  # optional
    inputs: List[InputFileConfig] = field(default_factory=list)  # optional input files


@dataclass
class OutputSinkConfig:
    type: Literal["csv", "parquet", "sqlite"]
    path: str
    exclude: List[str] = field(default_factory=list)
    table: str = "results"  # sqlite only

    resolved_path: Optional[Path] = None


@dataclass
class OutputConfig:
    sink: OutputSinkConfig


# ----------------- Reporting blocks ----------------- #

@dataclass
class ReportThemeConfig:
    """Theming options for report generation."""
    style: str = "plotly_white"
    colors: Optional[List[str]] = None
    font_family: str = "Segoe UI, Tahoma, Geneva, Verdana, sans-serif"


@dataclass
class PlotConfig:
    """Configuration for a single plot."""
    type: Literal["line", "bar", "scatter", "box", "violin", "heatmap", "surface_3d", "parallel_coordinates", "execution_scatter", "coverage_heatmap"]

    # Variable selection
    x_var: Optional[str] = None
    y_var: Optional[str] = None  # For scatter, surface_3d
    z_metric: Optional[str] = None  # For heatmap, surface_3d

    # Grouping/coloring
    group_by: Optional[str] = None
    color_by: Optional[str] = None
    size_by: Optional[str] = None

    # Labels & titles
    title: Optional[str] = None
    xaxis_label: Optional[str] = None
    yaxis_label: Optional[str] = None

    # Axis scale
    log_x: bool = False  # Use logarithmic scale on the x-axis
    log_y: bool = False  # Use logarithmic scale on the y-axis

    # Axis limits as [min, max], always in data units (not log units)
    xaxis_range: Optional[List[float]] = None
    yaxis_range: Optional[List[float]] = None

    # Plot-specific options
    colorscale: str = "Viridis"
    show_error_bars: bool = True
    show_outliers: bool = True  # For box plots

    # Sizing
    height: Optional[int] = None
    width: Optional[int] = None

    # Special flags
    per_variable: bool = False  # Generate one plot per swept variable
    include_metric: bool = True  # For parallel_coordinates

    # Coverage heatmap options
    row_vars: Optional[List[str]] = None  # Variables for row multi-index
    col_var: Optional[str] = None  # Variable for columns
    aggregation: str = "mean"  # Aggregation function: mean, median, count, std, min, max
    show_missing: bool = True  # Highlight NaN values with distinct color
    sort_rows_by: str = "index"  # Sort rows by: "index" (variable values) or "values" (metric values)
    sort_cols_by: str = "index"  # Sort columns by: "index" (variable values) or "values" (metric values)
    sort_ascending: bool = False  # Sort direction for "values" mode (False = highest values first)


@dataclass
class MetricPlotsConfig:
    """Plot configurations for a specific metric."""
    plots: List[PlotConfig] = field(default_factory=list)


@dataclass
class SectionConfig:
    """Which sections to include in report."""
    test_summary: bool = True
    best_results: bool = True
    variable_impact: bool = True
    parallel_coordinates: bool = True
    bayesian_evolution: bool = True
    bayesian_parameter_evolution: bool = False  # Disabled by default (verbose with many params)
    resource_sampling: bool = True              # Auto-enabled when resource summary CSV exists
    custom_plots: bool = True
    gallery: bool = True                        # Auto-enabled when gallery is configured and images exist
    versions: bool = True                       # Auto-enabled when version probe data exists
    hardware_counters: bool = True              # Shown when the PAPI probe recorded metrics


@dataclass
class BestResultsConfig:
    """Configuration for best results section."""
    top_n: int = 5
    show_command: bool = True
    min_samples: int = 1  # Minimum number of samples required to consider a configuration


@dataclass
class PlotDefaultsConfig:
    """Default sizing and margins for plots."""
    height: int = 500
    width: Optional[int] = None
    margin: Optional[Dict[str, int]] = None


@dataclass
class GalleryConfig:
    """Configuration for the per-execution image gallery section.

    The gallery embeds per-test images (e.g., CFD thumbnails) into the HTML report
    so users can eyeball whether a run "looks right" before trusting its metrics.

    Images are discovered two ways (both can be combined):
      1. Convention: any file matching ``pattern`` inside ``folder`` within each
         execution directory is picked up automatically (zero config beyond enabling).
      2. Explicit: each entry in ``sources`` is a Jinja2 template resolved per
         execution (context: execution vars + built-ins like execution_dir).

    Attributes:
        enabled: Whether to render the gallery section.
        folder: Convention folder (relative to each execution dir) scanned for images.
        sources: Explicit list of templated image paths, resolved per execution.
        pattern: Glob used when scanning the convention folder.
        max_width: If set, downscale wider images to this width in pixels (requires
            Pillow; without Pillow the original image is embedded and a warning is logged).
        caption_vars: Variable names shown as the caption under each execution's images
            (defaults to the report's report_vars when omitted).
        title: Heading for the gallery section.
    """
    enabled: bool = False
    folder: str = "images"
    sources: Optional[List[str]] = None
    pattern: str = "*.png"
    max_width: Optional[int] = None
    caption_vars: Optional[List[str]] = None
    title: str = "Image Gallery"


@dataclass
class ReportingConfig:
    """Complete reporting configuration."""
    enabled: bool = False
    output_dir: Optional[Path] = None
    output_filename: str = "analysis_report.html"

    theme: ReportThemeConfig = field(default_factory=ReportThemeConfig)
    sections: SectionConfig = field(default_factory=SectionConfig)
    best_results: BestResultsConfig = field(default_factory=BestResultsConfig)

    metrics: Dict[str, MetricPlotsConfig] = field(default_factory=dict)
    default_plots: List[PlotConfig] = field(default_factory=list)

    plot_defaults: PlotDefaultsConfig = field(default_factory=PlotDefaultsConfig)
    gallery: GalleryConfig = field(default_factory=GalleryConfig)


@dataclass
class GenericBenchmarkConfig:
    benchmark: BenchmarkConfig
    vars: Dict[str, VarConfig]
    command: CommandConfig
    scripts: List[ScriptConfig]
    output: OutputConfig
    constraints: List[ConstraintConfig] = field(default_factory=list)
    reporting: Optional[ReportingConfig] = None
    hooks: List[HookConfig] = field(default_factory=list)
