
from iops.logger import HasLogger
from iops.execution.planner import (BasePlanner, STATUS_FILENAME, TRACE_FILENAME_PREFIX,
                                    GPU_TRACE_FILENAME_PREFIX, IO_TRACE_FILENAME_PREFIX,
                                    IO_TARGETS_FILENAME_PREFIX)
from iops.execution.executors import BaseExecutor
from iops.execution.hooks import HookManager, describe_hook_trigger
from iops.cache import ExecutionCache
from iops.config.models import GenericBenchmarkConfig
from iops.results.writer import save_test_execution
from iops.results.status_rollup import StatusRollup, exec_key_for
from iops.fileutils import atomic_write_json
from iops.reporting.config_template import serialize_reporting_config, save_report_config_template
from iops.papi.collect import cache_entry_matches
from iops.papi.env import PAPI_DIRNAME
from iops.config.models import papi_active

from typing import Optional, List, Set, Dict, Any, Iterable
from pathlib import Path
from jinja2 import Template, StrictUndefined
from jinja2.exceptions import UndefinedError
from datetime import datetime
import concurrent.futures
import json
import signal
import sys
import subprocess
import shlex
import shutil
import socket
import glob
import csv
import threading

# IOPS metadata filename
METADATA_FILENAME = "__iops_run_metadata.json"

# Resource trace summary filename
RESOURCE_SUMMARY_FILENAME = "__iops_resource_summary.csv"

# Sentinel used as the "script" of resource sampling metrics in run metadata, so
# the report can tell them apart from benchmark metrics produced by parser scripts.
RESOURCE_SAMPLING_SCRIPT = "__iops_resource_sampling"
PAPI_SCRIPT = "__iops_papi"

# Copy of the input YAML configuration file
CONFIG_COPY_FILENAME = "__iops_config.yaml"


def _get_iops_version() -> str:
    """Load the IOPS version from the VERSION file."""
    version_file = Path(__file__).parent.parent / "VERSION"
    if version_file.exists():
        with version_file.open() as f:
            return f.read().strip()
    return "unknown"


def _parse_trace_float(value) -> Optional[float]:
    """Parse a numeric GPU trace field, returning None when unavailable.

    nvidia-smi emits "[N/A]" (or "[Not Supported]") for fields a device does
    not expose. Unified-memory parts such as the GB10 report this for memory,
    so an unsupported field must be dropped on its own rather than discarding
    the valid fields sampled alongside it.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# GPU trace columns collected per GPU, mapped to their per_gpu_data key.
_GPU_TRACE_FIELDS = (
    ('util_gpu', 'utilization_gpu_pct'),
    ('util_mem', 'utilization_mem_pct'),
    ('mem_used', 'memory_used_mib'),
    ('temp', 'temperature_c'),
    ('power', 'power_draw_w'),
)


class IOPSRunner(HasLogger):
    def __init__(self, cfg: GenericBenchmarkConfig, args):
        super().__init__()
        self.cfg = cfg
        self.args = args
        self.planner = BasePlanner.build(cfg=self.cfg)

        # Initialize cache if cache_file is configured (always populate, use only with --use-cache)
        self.cache: Optional[ExecutionCache] = None
        self.use_cache_reads = args.use_cache  # Flag to control reading from cache

        if cfg.benchmark.cache_file:
            exclude_vars = cfg.benchmark.cache_exclude_vars or []

            # For Bayesian optimization, configure cache to return best results
            # instead of most recent (improves optimization consistency)
            objective_metric = None
            objective = "maximize"
            if cfg.benchmark.search_method == "bayesian" and cfg.benchmark.bayesian_config:
                objective_metric = cfg.benchmark.bayesian_config.objective_metric
                objective = cfg.benchmark.bayesian_config.objective or "maximize"

            self.cache = ExecutionCache(
                cfg.benchmark.cache_file,
                exclude_vars=exclude_vars,
                objective_metric=objective_metric,
                objective=objective,
            )

            if args.use_cache:
                stats = self.cache.get_cache_stats()
                self.logger.info(
                    f"Cache: ENABLED for reads and writes "
                    f"({stats['total_entries']} entries, {stats['unique_parameter_sets']} unique parameter sets)"
                )
            else:
                self.logger.info("Cache: WRITE-ONLY mode (use --use-cache to enable reads)")
        elif args.use_cache:
            self.logger.warning(
                "Cache requested (--use-cache) but benchmark.cache_file not configured. "
                "Cache disabled."
            )

        # Check for single-allocation mode (must be done after cache initialization, before executor)
        self.kickoff_mode = self._is_kickoff_mode()
        kickoff_path = None

        if self.kickoff_mode:
            # Single-allocation mode: prepare all tests upfront and generate execution script
            # Pass cache for filtering out cached tests (if --use-cache is enabled)
            cache_for_kickoff = self.cache if self.use_cache_reads else None
            kickoff_path = self.planner.prepare_kickoff_mode(cache=cache_for_kickoff)

        # Create executor (single-allocation mode requires kickoff_path)
        self.executor = BaseExecutor.build(cfg=self.cfg, kickoff_path=kickoff_path)

        # Pass runner reference to executor for job tracking (used by SLURM)
        self.executor.set_runner(self)

        # Run-root status roll-up: a single aggregate of per-repetition status
        # that watch/find can read instead of scanning every execution folder.
        # Created at run() start when execution tracking is enabled.
        self.status_rollup: Optional[StatusRollup] = None

        # Cache-only mode: skip tests not in cache instead of executing
        self.cache_only = getattr(args, 'cache_only', False) and self.cache is not None
        if self.cache_only:
            self.logger.info("Cache-only mode: uncached tests will be SKIPPED")

        # Statistics
        self.cache_hits = 0
        self.cache_misses = 0
        self.skipped_cache_only = 0  # Tests skipped due to cache-only mode

        # Track actual output path (rendered from template)
        self.actual_output_path: Optional[Path] = None

        # Budget tracking
        self.max_core_hours: Optional[float] = None
        self.accumulated_core_hours: float = 0.0
        self.saved_core_hours: float = 0.0  # Core-hours saved by cache hits
        self.budget_exceeded: bool = False

        # Determine effective budget (CLI overrides config)
        if hasattr(args, 'max_core_hours') and args.max_core_hours is not None:
            self.max_core_hours = args.max_core_hours
        elif cfg.benchmark.max_core_hours is not None:
            self.max_core_hours = cfg.benchmark.max_core_hours

        # Prepare cores expression template (defaults to 1 if not specified)
        self.cores_expr = cfg.benchmark.cores_expr or "1"
        self.cores_template = Template(self.cores_expr, undefined=StrictUndefined)

        if self.max_core_hours is not None:
            self.logger.info(f"Budget: {self.max_core_hours} core-hours (cores expr: {self.cores_expr})")

        # Determine estimated time scenarios (CLI overrides config)
        # Validation is done in main.py _validate_args()
        self.estimated_time_scenarios: List[float] = []
        if hasattr(args, 'time_estimate') and args.time_estimate is not None and isinstance(args.time_estimate, str):
            self.estimated_time_scenarios = [float(x.strip()) for x in args.time_estimate.split(',')]
        elif cfg.benchmark.estimated_time_seconds is not None:
            self.estimated_time_scenarios = [cfg.benchmark.estimated_time_seconds]

        # Keep single value for backward compatibility
        self.estimated_time_seconds: Optional[float] = self.estimated_time_scenarios[0] if self.estimated_time_scenarios else None

        # Get expected metrics from configuration
        self.expected_metrics = self._get_expected_metrics()

        if self.cache and self.expected_metrics:
            self.logger.debug(
                f"Cache validation: Expecting {len(self.expected_metrics)} metrics: "
                f"{sorted(self.expected_metrics)}"
            )

        # Track submitted SLURM jobs for cleanup on interrupt
        self.submitted_job_ids: Set[str] = set()
        self.interrupted = False

        # Track system info collected from compute nodes
        # Key: hostname, Value: full sysinfo dict
        self.collected_system_info: Dict[str, Dict[str, Any]] = {}

        # Track completed tests for resource trace aggregation
        self.completed_tests: List = []

        # Register signal handler for Ctrl+C (SIGINT)
        signal.signal(signal.SIGINT, self._signal_handler)

        # Parallel execution setup
        cli_parallel = getattr(args, 'parallel', None)
        # Guard against Mock objects from tests
        if not isinstance(cli_parallel, int):
            cli_parallel = None
        config_parallel = cfg.benchmark.parallel
        requested_parallel = cli_parallel if cli_parallel is not None else config_parallel
        planner_max = self.planner.max_parallel()
        self.effective_parallel = min(requested_parallel, planner_max)

        # Kickoff mode is incompatible with parallel execution
        if self.kickoff_mode and self.effective_parallel > 1:
            self.logger.warning("parallel ignored in single-allocation mode (kickoff)")
            self.effective_parallel = 1

        if self.effective_parallel < requested_parallel:
            self.logger.warning(
                f"Planner '{cfg.benchmark.search_method}' limits parallelism "
                f"to {self.effective_parallel} (requested: {requested_parallel})"
            )

        if self.effective_parallel > 1:
            self.logger.info(f"Parallel execution: {self.effective_parallel} concurrent tests")

        # Run-level hooks (user commands fired on run events). --no-hooks
        # disables them; compare with True since tests pass Mock args.
        self.hooks: Optional[HookManager] = None
        # Why the run stopped early: "fail_fast" (a failure with --fail-fast) or
        # "missing_results" (the first executed test lacked expected results).
        self.stop_reason: Optional[str] = None
        self._first_result_checked = False
        if cfg.hooks:
            if getattr(args, 'no_hooks', False) is True:
                self.logger.info(f"Hooks: {len(cfg.hooks)} configured, disabled by --no-hooks")
            else:
                self.hooks = HookManager(
                    hooks=cfg.hooks,
                    benchmark_name=cfg.benchmark.name,
                    workdir=Path(cfg.benchmark.workdir),
                    logger=self.logger,
                )
                self.logger.info(f"Hooks: {len(cfg.hooks)} configured")

        # Thread safety locks for parallel execution
        self._jobs_lock = threading.Lock()
        self._writer_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._budget_lock = threading.Lock()
        self._papi_registered: Set[str] = set()  # guarded by _cache_lock

        # Thread pool (created in run(), stored for signal handler access)
        self._thread_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None

    def _is_kickoff_mode(self) -> bool:
        """
        Check if the runner is configured for single-allocation mode.

        Single-allocation mode is enabled when:
        - executor is "slurm"
        - slurm_options.allocation.mode is "single"

        Returns:
            True if single-allocation mode is enabled, False otherwise
        """
        if self.cfg.benchmark.executor != "slurm":
            return False

        slurm_opts = self.cfg.benchmark.slurm_options
        if slurm_opts is None:
            return False

        allocation = slurm_opts.allocation
        if allocation is None:
            return False

        return allocation.mode == "single"

    def _get_expected_metrics(self) -> set:
        """Get set of expected metric names from configuration."""
        expected = set()
        for script in self.cfg.scripts:
            if script.parser and script.parser.metrics:
                for metric in script.parser.metrics:
                    expected.add(metric.name)
        return expected

    def _track_system_info(self, test) -> None:
        """
        Track system info from a completed test.

        Collects unique system configurations by hostname. If multiple nodes
        are used, each unique configuration is stored.

        Args:
            test: Completed ExecutionInstance with potential __sysinfo in metadata
        """
        sysinfo = test.metadata.get("__sysinfo")
        if not sysinfo:
            return

        hostname = sysinfo.get("hostname", "unknown")
        if hostname not in self.collected_system_info:
            self.collected_system_info[hostname] = sysinfo
            self.logger.debug(
                f"  [SysInfo] New node discovered: {hostname} "
                f"({sysinfo.get('cpu_model', 'unknown CPU')}, "
                f"{sysinfo.get('cpu_cores', '?')} cores)"
            )

    def _aggregate_system_info(self) -> Dict[str, Any]:
        """
        Aggregate collected system info into a summary for the report.

        Returns a dictionary with:
        - nodes: List of unique hostnames
        - node_count: Number of unique nodes used
        - hardware: Summarized hardware info (if consistent across nodes)
        - filesystems: All parallel filesystems discovered
        - interconnect: InfiniBand devices (if any)
        - nodes_detail: Full details per node

        Returns:
            Dictionary with aggregated system environment info
        """
        if not self.collected_system_info:
            return {}

        nodes = list(self.collected_system_info.keys())
        node_count = len(nodes)

        # Collect unique values for each field
        cpu_models = set()
        total_cores = []
        total_memory = []
        kernels = set()
        os_names = set()
        all_filesystems = set()
        all_ib_devices = set()

        for info in self.collected_system_info.values():
            if info.get('cpu_model'):
                cpu_models.add(info['cpu_model'])
            if info.get('cpu_cores'):
                total_cores.append(info['cpu_cores'])
            if info.get('memory_kb'):
                total_memory.append(info['memory_kb'])
            if info.get('kernel'):
                kernels.add(info['kernel'])
            if info.get('os'):
                os_names.add(info['os'])
            if info.get('filesystems'):
                # Parse "type:mount,type:mount" format
                for fs in info['filesystems'].split(','):
                    fs = fs.strip()
                    if fs and ':' in fs:
                        all_filesystems.add(fs)
            if info.get('ib_devices'):
                for dev in info['ib_devices'].split(','):
                    dev = dev.strip()
                    if dev:
                        all_ib_devices.add(dev)

        # Build summary
        result = {
            "nodes": nodes,
            "node_count": node_count,
        }

        # Hardware summary (show range if values differ)
        if cpu_models:
            result["cpu_model"] = list(cpu_models)[0] if len(cpu_models) == 1 else list(cpu_models)

        if total_cores:
            if len(set(total_cores)) == 1:
                result["cpu_cores_per_node"] = total_cores[0]
            else:
                result["cpu_cores_per_node"] = f"{min(total_cores)}-{max(total_cores)}"

        if total_memory:
            # Convert KB to GB for readability
            memory_gb = [m / (1024 * 1024) for m in total_memory]
            if len(set(total_memory)) == 1:
                result["memory_gb_per_node"] = round(memory_gb[0], 1)
            else:
                result["memory_gb_per_node"] = f"{round(min(memory_gb), 1)}-{round(max(memory_gb), 1)}"

        if kernels:
            result["kernel"] = list(kernels)[0] if len(kernels) == 1 else list(kernels)

        if os_names:
            result["os"] = list(os_names)[0] if len(os_names) == 1 else list(os_names)

        if all_filesystems:
            result["filesystems"] = sorted(list(all_filesystems))

        if all_ib_devices:
            result["interconnect"] = sorted(list(all_ib_devices))

        # Include full per-node details for comprehensive reports
        result["nodes_detail"] = self.collected_system_info

        return result

    def _compute_trace_metrics(self, trace_files: List[Path]) -> Dict[str, Any]:
        """
        Compute aggregated metrics from trace files.

        Reads all trace CSV files (one per node) and computes summary metrics.

        Args:
            trace_files: List of paths to __iops_trace_*.csv files

        Returns:
            Dictionary with aggregated metrics:
            - mem_peak_gb: Maximum memory used across all nodes
            - mem_avg_gb: Average memory used
            - mem_peak_per_node_gb: Peak memory per node (max of node peaks)
            - cpu_avg_pct: Average CPU utilization across all samples and cores
            - cpu_max_pct: Peak CPU utilization
            - cpu_imbalance_pct: Max - Min core utilization (load balancing indicator)
            - nodes_traced: Number of nodes with trace data
            - samples_collected: Total number of samples
            - trace_duration_s: Time span of trace data
        """
        all_cpu_user = []
        all_cpu_system = []
        all_mem_used_kb = []
        per_node_mem_peak = {}
        per_core_max_cpu = {}
        timestamps = []
        nodes_seen = set()

        for trace_file in trace_files:
            try:
                with open(trace_file, 'r', newline='') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        try:
                            hostname = row.get('hostname', 'unknown')
                            nodes_seen.add(hostname)

                            # Parse values
                            ts = float(row.get('timestamp', 0))
                            cpu_user = float(row.get('cpu_user_pct', 0))
                            cpu_system = float(row.get('cpu_system_pct', 0))
                            mem_total = int(row.get('mem_total_kb', 0))
                            mem_avail = int(row.get('mem_available_kb', 0))

                            timestamps.append(ts)
                            all_cpu_user.append(cpu_user)
                            all_cpu_system.append(cpu_system)

                            # Calculate memory used
                            mem_used = mem_total - mem_avail
                            all_mem_used_kb.append(mem_used)

                            # Track per-node peak memory
                            if hostname not in per_node_mem_peak:
                                per_node_mem_peak[hostname] = 0
                            per_node_mem_peak[hostname] = max(per_node_mem_peak[hostname], mem_used)

                            # Track per-core CPU for imbalance calculation
                            core = row.get('core', '0')
                            core_key = f"{hostname}:{core}"
                            cpu_total = cpu_user + cpu_system
                            if core_key not in per_core_max_cpu:
                                per_core_max_cpu[core_key] = 0
                            per_core_max_cpu[core_key] = max(per_core_max_cpu[core_key], cpu_total)

                        except (ValueError, KeyError) as e:
                            self.logger.debug(f"Skipping malformed trace row: {e}")
                            continue

            except Exception as e:
                self.logger.debug(f"Failed to read trace file {trace_file}: {e}")
                continue

        # Compute aggregated metrics
        metrics = {
            "nodes_traced": len(nodes_seen),
            "samples_collected": len(timestamps),
        }

        if not timestamps:
            return metrics

        # Memory metrics (convert KB to GB)
        if all_mem_used_kb:
            metrics["mem_peak_gb"] = round(max(all_mem_used_kb) / (1024 * 1024), 3)
            metrics["mem_avg_gb"] = round(sum(all_mem_used_kb) / len(all_mem_used_kb) / (1024 * 1024), 3)

        if per_node_mem_peak:
            # Peak per node is the max of all node peaks
            metrics["mem_peak_per_node_gb"] = round(max(per_node_mem_peak.values()) / (1024 * 1024), 3)

        # CPU metrics
        if all_cpu_user and all_cpu_system:
            all_cpu_total = [u + s for u, s in zip(all_cpu_user, all_cpu_system)]
            metrics["cpu_avg_pct"] = round(sum(all_cpu_total) / len(all_cpu_total), 2)
            metrics["cpu_max_pct"] = round(max(all_cpu_total), 2)

        # CPU imbalance (difference between most and least utilized cores)
        if per_core_max_cpu:
            max_core_cpu = max(per_core_max_cpu.values())
            min_core_cpu = min(per_core_max_cpu.values())
            metrics["cpu_imbalance_pct"] = round(max_core_cpu - min_core_cpu, 2)

        # Trace duration
        if len(timestamps) >= 2:
            metrics["trace_duration_s"] = round(max(timestamps) - min(timestamps), 2)
        else:
            metrics["trace_duration_s"] = 0

        return metrics

    def _compute_gpu_trace_metrics(self, trace_files: List[Path]) -> Dict[str, Any]:
        """
        Compute aggregated metrics from GPU trace files.

        Metrics are computed **per GPU** first, then aggregated across GPUs.
        This prevents idle GPUs from dragging down averages (e.g. a machine
        with 2 GPUs but only 1 used should report the active GPU's stats).

        Per-GPU stats:
        - avg utilization, avg power, avg temperature, peak memory, energy

        Aggregation across GPUs:
        - Utilization/power/temperature: reported per GPU (gpu_N_*) and as
          overall max-of-averages for quick comparison
        - Energy: summed across all GPUs (total consumption)
        - Memory: max across all GPUs

        Args:
            trace_files: List of paths to __iops_gpu_trace_*.csv files

        Returns:
            Dictionary with per-GPU and aggregated GPU metrics
        """
        timestamps = []

        # Per-GPU data collection
        # Key: gpu_key (e.g. "node01:gpu0"), Value: dict of lists
        per_gpu_data = {}

        for trace_file in trace_files:
            try:
                with open(trace_file, 'r', newline='') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        # The timestamp keys the sample; without it the row
                        # can't be placed on the power/duration timeline.
                        ts = _parse_trace_float(row.get('timestamp'))
                        if ts is None:
                            self.logger.debug(
                                f"Skipping GPU trace row with unparsable timestamp: "
                                f"{row.get('timestamp')!r}")
                            continue
                        timestamps.append(ts)

                        hostname = row.get('hostname', 'unknown')
                        gpu_idx = row.get('gpu_index', '0')
                        gpu_key = f"{hostname}:gpu{gpu_idx}"

                        if gpu_key not in per_gpu_data:
                            per_gpu_data[gpu_key] = {
                                'util_gpu': [], 'util_mem': [], 'mem_used': [],
                                'temp': [], 'power': [], 'power_series': [],
                            }
                        d = per_gpu_data[gpu_key]

                        # Fields are parsed independently: a device that does
                        # not report one metric still contributes the others.
                        for key, column in _GPU_TRACE_FIELDS:
                            value = _parse_trace_float(row.get(column))
                            if value is not None:
                                d[key].append(value)

                        power = _parse_trace_float(row.get('power_draw_w'))
                        if power is not None:
                            d['power_series'].append((ts, power))

            except Exception as e:
                self.logger.debug(f"Failed to read GPU trace file {trace_file}: {e}")
                continue

        metrics = {
            "gpu_count": len(per_gpu_data),
            "gpu_samples_collected": len(timestamps),
        }

        if not per_gpu_data:
            return metrics

        # Compute per-GPU summaries and add per-GPU columns
        gpu_avg_utils = []
        gpu_avg_powers = []
        gpu_avg_temps = []
        gpu_peak_mems = []
        gpu_energies = []

        # Multi-node traces use different column names so same-indexed GPUs on
        # different hosts don't overwrite each other.
        hosts_in_data = {k.split(":")[0] for k in per_gpu_data.keys()}
        multi_node = len(hosts_in_data) > 1

        for gpu_key in sorted(per_gpu_data.keys()):
            d = per_gpu_data[gpu_key]
            hostname, gpu_part = gpu_key.split(":", 1)  # e.g. "node01.foo", "gpu0"
            if multi_node:
                short_host = hostname.split(".")[0].replace("-", "_")
                gpu_label = f"{short_host}_{gpu_part}"
            else:
                gpu_label = gpu_part

            # Each metric is emitted only if the device reported it, so an
            # unsupported field costs just its own column.
            if d['util_gpu']:
                avg_util = sum(d['util_gpu']) / len(d['util_gpu'])
                gpu_avg_utils.append(avg_util)
                metrics[f"{gpu_label}_avg_utilization_pct"] = round(avg_util, 2)

            if d['power']:
                avg_power = sum(d['power']) / len(d['power'])
                gpu_avg_powers.append(avg_power)
                metrics[f"{gpu_label}_avg_power_w"] = round(avg_power, 2)

            if d['temp']:
                avg_temp = sum(d['temp']) / len(d['temp'])
                gpu_avg_temps.append(avg_temp)
                metrics[f"{gpu_label}_avg_temperature_c"] = round(avg_temp, 2)

            if d['mem_used']:
                peak_mem = max(d['mem_used'])
                gpu_peak_mems.append(peak_mem)
                metrics[f"{gpu_label}_mem_peak_mib"] = round(peak_mem, 2)

            # Energy: trapezoidal integration of power over time
            if d['power_series']:
                energy_j = 0.0
                series = sorted(d['power_series'], key=lambda x: x[0])
                for i in range(1, len(series)):
                    dt = series[i][0] - series[i - 1][0]
                    avg_p = (series[i][1] + series[i - 1][1]) / 2.0
                    energy_j += avg_p * dt
                gpu_energies.append(energy_j)
                metrics[f"{gpu_label}_energy_j"] = round(energy_j, 2)

        # Aggregate across GPUs (use max-of-averages so idle GPUs don't drag stats down).
        # Each aggregate is skipped when no GPU reported the underlying field.
        def peaks_of(key):
            return [max(d[key]) for d in per_gpu_data.values() if d[key]]

        mem_utils = [sum(d['util_mem']) / len(d['util_mem'])
                     for d in per_gpu_data.values() if d['util_mem']]

        if gpu_avg_utils:
            metrics["gpu_avg_utilization_pct"] = round(max(gpu_avg_utils), 2)
            metrics["gpu_max_utilization_pct"] = round(max(peaks_of('util_gpu')), 2)
        if mem_utils:
            metrics["gpu_avg_mem_utilization_pct"] = round(max(mem_utils), 2)
        if gpu_peak_mems:
            metrics["gpu_mem_peak_mib"] = round(max(gpu_peak_mems), 2)
        if gpu_avg_temps:
            metrics["gpu_avg_temperature_c"] = round(max(gpu_avg_temps), 2)
            metrics["gpu_max_temperature_c"] = round(max(peaks_of('temp')), 2)
        if gpu_avg_powers:
            metrics["gpu_avg_power_w"] = round(max(gpu_avg_powers), 2)
            metrics["gpu_max_power_w"] = round(max(peaks_of('power')), 2)

        # Energy: sum across all GPUs (total consumption)
        if gpu_energies:
            metrics["gpu_energy_j"] = round(sum(gpu_energies), 2)

        # Trace duration
        if len(timestamps) >= 2:
            metrics["gpu_trace_duration_s"] = round(max(timestamps) - min(timestamps), 2)
        else:
            metrics["gpu_trace_duration_s"] = 0

        return metrics

    def _compute_io_trace_metrics(self, trace_files: List[Path]) -> Dict[str, Any]:
        """
        Compute aggregated metrics from I/O trace files.

        Rows are per-interval deltas tagged with the counter source ('block' for
        local devices, 'nfs' for NFS mounts) and carry the interval they cover,
        so rates are computed from the measured elapsed time rather than from
        the configured sampling interval (sleep drifts under load).

        Sources are disjoint on a client node: NFS traffic never reaches a block
        device and local disk traffic never appears in the NFS counters, so the
        totals can be summed as well as reported separately.

        Volume metrics use 1024-based units, consistent with the memory metrics.

        Args:
            trace_files: List of paths to __iops_io_trace_*.csv files

        Returns:
            Dictionary with aggregated I/O metrics
        """
        per_source_read = {}
        per_source_write = {}
        total_read_ops = 0.0
        total_write_ops = 0.0
        nodes_seen = set()

        # Elapsed time actually covered per node, summed over its samples. Using
        # last-minus-first timestamps would drop the interval before the first
        # emitted row, which is the baseline-to-first-sample window.
        covered_s = {}
        # Instantaneous per-node rates, keyed by (hostname, timestamp)
        sample_read_bytes = {}
        sample_write_bytes = {}
        sample_interval = {}

        # Time each node actually moved data, per direction. Sampling covers the
        # whole script, most of which is usually not I/O, so an average taken
        # over the full window answers "how much did this job move per second of
        # runtime" rather than "how fast was the storage while in use".
        read_active_s = {}
        write_active_s = {}

        for trace_file in trace_files:
            try:
                with open(trace_file, 'r', newline='') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        try:
                            hostname = row.get('hostname', 'unknown')
                            source = row.get('source', 'unknown')
                            ts = float(row.get('timestamp', 0))
                            interval = float(row.get('interval_s', 0))
                            read_bytes = float(row.get('read_bytes', 0))
                            write_bytes = float(row.get('write_bytes', 0))
                            read_ops = float(row.get('read_ops', 0))
                            write_ops = float(row.get('write_ops', 0))
                        except (ValueError, KeyError) as e:
                            self.logger.debug(f"Skipping malformed I/O trace row: {e}")
                            continue

                        if interval <= 0:
                            # No measurable elapsed time, so no rate to derive
                            continue

                        nodes_seen.add(hostname)
                        per_source_read[source] = per_source_read.get(source, 0.0) + read_bytes
                        per_source_write[source] = per_source_write.get(source, 0.0) + write_bytes
                        total_read_ops += read_ops
                        total_write_ops += write_ops

                        key = (hostname, ts)
                        sample_read_bytes[key] = sample_read_bytes.get(key, 0.0) + read_bytes
                        sample_write_bytes[key] = sample_write_bytes.get(key, 0.0) + write_bytes
                        if key not in sample_interval:
                            sample_interval[key] = interval
                            covered_s[hostname] = covered_s.get(hostname, 0.0) + interval

            except Exception as e:
                self.logger.debug(f"Failed to read I/O trace file {trace_file}: {e}")
                continue

        metrics = {
            "io_nodes_traced": len(nodes_seen),
            "io_samples_collected": len(sample_interval),
        }

        if not sample_interval:
            return metrics

        # A sample counts as active for a direction when that direction moved
        # anything, summed across the devices sampled on that node at that instant.
        for (hostname, _ts), interval in sample_interval.items():
            key = (hostname, _ts)
            if sample_read_bytes.get(key, 0.0) > 0:
                read_active_s[hostname] = read_active_s.get(hostname, 0.0) + interval
            if sample_write_bytes.get(key, 0.0) > 0:
                write_active_s[hostname] = write_active_s.get(hostname, 0.0) + interval

        total_read = sum(per_source_read.values())
        total_write = sum(per_source_write.values())

        gib = 1024 ** 3
        mib = 1024 ** 2

        metrics["io_read_gb"] = round(total_read / gib, 3)
        metrics["io_write_gb"] = round(total_write / gib, 3)

        # Per-source breakdown: the point of the probe is telling a local disk
        # apart from a network filesystem, so always emit both columns even when
        # one source contributed nothing.
        metrics["io_disk_read_gb"] = round(per_source_read.get('block', 0.0) / gib, 3)
        metrics["io_disk_write_gb"] = round(per_source_write.get('block', 0.0) / gib, 3)
        metrics["io_nfs_read_gb"] = round(per_source_read.get('nfs', 0.0) / gib, 3)
        metrics["io_nfs_write_gb"] = round(per_source_write.get('nfs', 0.0) / gib, 3)

        # Duration is the longest window any single node covered. Nodes sample
        # independently, so this is the wall-clock span the totals span.
        duration = max(covered_s.values())
        metrics["io_trace_duration_s"] = round(duration, 2)

        if duration > 0:
            # Aggregate throughput: everything all nodes moved, over the window
            metrics["io_read_mbs_avg"] = round(total_read / mib / duration, 2)
            metrics["io_write_mbs_avg"] = round(total_write / mib / duration, 2)
            metrics["io_read_iops_avg"] = round(total_read_ops / duration, 2)
            metrics["io_write_iops_avg"] = round(total_write_ops / duration, 2)

        # Same totals over the busy window only. The pair tells you two different
        # things: the *_avg figures are diluted by however much of the job was
        # not doing I/O, the *_active figures are the rate while it was.
        read_active = max(read_active_s.values()) if read_active_s else 0.0
        write_active = max(write_active_s.values()) if write_active_s else 0.0
        metrics["io_read_active_s"] = round(read_active, 2)
        metrics["io_write_active_s"] = round(write_active, 2)
        metrics["io_read_mbs_active"] = round(total_read / mib / read_active, 2) if read_active > 0 else 0.0
        metrics["io_write_mbs_active"] = round(total_write / mib / write_active, 2) if write_active > 0 else 0.0

        # Peak is per node: samples on different nodes are not clock-aligned, so
        # summing them at a shared instant would be fiction.
        metrics["io_read_mbs_peak_per_node"] = round(
            max(sample_read_bytes[k] / mib / sample_interval[k] for k in sample_interval), 2)
        metrics["io_write_mbs_peak_per_node"] = round(
            max(sample_write_bytes[k] / mib / sample_interval[k] for k in sample_interval), 2)

        return metrics

    def _collect_unresolved_io_paths(self, execution_dir: Path) -> Dict[str, str]:
        """
        Read the I/O targets files an execution's nodes wrote, and return the
        configured paths that resolved to no countable storage.

        A path on tmpfs or ramfs has no block device and no NFS mount behind it,
        so the sampler has nothing to read and the metrics come back zero. That
        looks identical to a benchmark that did no I/O, which is why it is worth
        saying out loud rather than leaving the user to guess.

        Returns:
            Mapping of path to the filesystem type it landed on
        """
        unresolved = {}
        pattern = str(execution_dir / f"{IO_TARGETS_FILENAME_PREFIX}*.json")
        for targets_file in glob.glob(pattern):
            try:
                with open(targets_file, 'r') as f:
                    data = json.load(f)
            except Exception as e:
                self.logger.debug(f"Failed to read I/O targets file {targets_file}: {e}")
                continue

            for entry in data.get("paths", []):
                if entry.get("kind") == "none":
                    unresolved[entry.get("path", "?")] = entry.get("fstype") or "unknown"

        return unresolved

    def _aggregate_resource_traces(self, completed_tests: List) -> None:
        """
        Aggregate resource traces from all completed executions into a summary CSV.

        Creates __iops_resource_summary.csv in the run root directory with one row
        per execution+repetition, containing all user vars and aggregated resource metrics
        (CPU/memory, GPU, and I/O when available).

        This enables heatmap visualizations correlating variables with resource footprint.

        Args:
            completed_tests: List of completed ExecutionInstance objects
        """
        probes = self.cfg.benchmark.probes
        resource_sampling = probes.resource_sampling if probes else self.cfg.benchmark.trace_resources
        gpu_sampling = probes.gpu_sampling if probes else False
        io_sampling = probes.io_sampling if probes else False
        if not resource_sampling and not gpu_sampling and not io_sampling:
            return

        rows = []
        fieldnames = None
        # Configured io_paths that had no countable storage behind them, collected
        # across executions so the warning is emitted once rather than per test
        unresolved_io_paths = {}

        # Group tests by execution_id to handle repetitions
        tests_by_exec = {}
        for test in completed_tests:
            exec_id = test.execution_id
            rep = test.repetition
            key = (exec_id, rep)
            tests_by_exec[key] = test

        for (exec_id, rep), test in sorted(tests_by_exec.items()):
            if test.execution_dir is None:
                self.logger.debug(f"Skipping exec_{exec_id} rep_{rep}: no execution_dir")
                continue

            # Build row with all vars
            row = {
                "execution_id": f"exec_{exec_id:04d}",
                "repetition": rep,
            }
            for k, v in test.vars.items():
                if not k.startswith("__"):
                    row[k] = v

            has_data = False

            # CPU/memory trace files
            if resource_sampling:
                trace_pattern = str(test.execution_dir / f"{TRACE_FILENAME_PREFIX}*.csv")
                trace_files = [Path(f) for f in glob.glob(trace_pattern)]
                if trace_files:
                    try:
                        metrics = self._compute_trace_metrics(trace_files)
                        row.update(metrics)
                        has_data = True
                    except Exception as e:
                        self.logger.warning(f"Failed to aggregate CPU traces for exec_{exec_id} rep_{rep}: {e}")

            # GPU trace files
            if gpu_sampling:
                gpu_trace_pattern = str(test.execution_dir / f"{GPU_TRACE_FILENAME_PREFIX}*.csv")
                gpu_trace_files = [Path(f) for f in glob.glob(gpu_trace_pattern)]
                if gpu_trace_files:
                    try:
                        gpu_metrics = self._compute_gpu_trace_metrics(gpu_trace_files)
                        row.update(gpu_metrics)
                        has_data = True
                    except Exception as e:
                        self.logger.warning(f"Failed to aggregate GPU traces for exec_{exec_id} rep_{rep}: {e}")

            # I/O trace files
            if io_sampling:
                unresolved_io_paths.update(self._collect_unresolved_io_paths(test.execution_dir))
                io_trace_pattern = str(test.execution_dir / f"{IO_TRACE_FILENAME_PREFIX}*.csv")
                io_trace_files = [Path(f) for f in glob.glob(io_trace_pattern)]
                if io_trace_files:
                    try:
                        io_metrics = self._compute_io_trace_metrics(io_trace_files)
                        row.update(io_metrics)
                        has_data = True
                    except Exception as e:
                        self.logger.warning(f"Failed to aggregate I/O traces for exec_{exec_id} rep_{rep}: {e}")

            if has_data:
                rows.append(row)
                # Union across rows, first-seen order: executions may report
                # different metrics (a device can expose a field in one run and
                # report it unsupported in another, and an execution too short to
                # collect samples reports only the counters).
                if fieldnames is None:
                    fieldnames = list(row.keys())
                else:
                    fieldnames.extend(k for k in row.keys() if k not in fieldnames)
            else:
                self.logger.debug(f"No trace files found for exec_{exec_id} rep_{rep}")

        if unresolved_io_paths:
            details = ", ".join(f"{path} ({fstype})" for path, fstype in sorted(unresolved_io_paths.items()))
            self.logger.warning(
                f"I/O sampling found no countable storage behind: {details}. "
                f"These filesystems have no block device or NFS mount to read counters from, "
                f"so their traffic is not in the I/O metrics."
            )

        if not rows:
            self.logger.info("No resource traces to aggregate")
            return

        # Write summary CSV
        summary_path = Path(self.cfg.benchmark.workdir) / RESOURCE_SUMMARY_FILENAME
        try:
            with open(summary_path, 'w', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, restval="")
                writer.writeheader()
                writer.writerows(rows)

            self.logger.info(f"Resource trace summary: {summary_path} ({len(rows)} rows)")

            # Register resource metrics in run metadata so they appear in reports
            self._register_resource_metrics(fieldnames)

        except Exception as e:
            self.logger.warning(f"Failed to write resource summary: {e}")

    def _register_papi_metrics(self, names: Iterable[str]) -> None:
        """
        Append PAPI hardware-counter metric names to __iops_run_metadata.json.

        Safe to call from several threads and for cached as well as executed
        tests: the file is rewritten only when a name not yet registered appears.
        """
        with self._cache_lock:
            new = [n for n in dict.fromkeys(names) if n not in self._papi_registered]
            if not new:
                return
            metadata_path = self.cfg.benchmark.workdir / METADATA_FILENAME
            if not metadata_path.exists():
                return
            try:
                with open(metadata_path, 'r') as f:
                    metadata = json.load(f)
                metrics = metadata.setdefault('metrics', [])
                existing = {m['name'] for m in metrics}
                for name in new:
                    if name not in existing:
                        metrics.append({"name": name, "script": PAPI_SCRIPT})
                atomic_write_json(metadata_path, metadata, indent=2,
                                  default=self._json_serialize_helper)
                self._papi_registered.update(new)
            except Exception as e:
                self.logger.warning(f"Failed to register PAPI metrics: {e}")

    # Columns in the resource summary that are not metrics (identifiers or user vars)
    _RESOURCE_NON_METRIC_COLS = {"execution_id", "repetition"}

    def _register_resource_metrics(self, fieldnames: List[str]) -> None:
        """
        Append resource sampling metrics to __iops_run_metadata.json.

        This makes resource metrics (cpu_avg_pct, gpu_energy_j, etc.) available
        to the report system as regular metrics, so users can create custom plots
        with them just like benchmark metrics.

        Args:
            fieldnames: Column names from the resource summary CSV
        """
        metadata_path = self.cfg.benchmark.workdir / METADATA_FILENAME
        if not metadata_path.exists():
            return

        try:
            with open(metadata_path, 'r') as f:
                metadata = json.load(f)

            # Identify resource metric columns (not identifiers, not user vars)
            existing_var_names = set(self.cfg.vars.keys())
            existing_metric_names = set(m['name'] for m in metadata.get('metrics', []))

            for col in fieldnames:
                if col in self._RESOURCE_NON_METRIC_COLS:
                    continue
                if col in existing_var_names:
                    continue
                if col in existing_metric_names:
                    continue
                metadata['metrics'].append({
                    "name": col,
                    "script": RESOURCE_SAMPLING_SCRIPT,
                })

            atomic_write_json(metadata_path, metadata, indent=2, default=self._json_serialize_helper)

            self.logger.debug("Registered resource metrics in run metadata")

        except Exception as e:
            self.logger.debug(f"Failed to register resource metrics: {e}")

    def _signal_handler(self, signum, frame):
        """Handle Ctrl+C (SIGINT) to cancel all submitted SLURM jobs."""
        if self.interrupted:
            # Second Ctrl+C - force exit
            self.logger.warning("\nForce exit - some jobs may still be running")
            sys.exit(1)

        self.interrupted = True
        self.logger.info("\n" + "=" * 70)
        self.logger.info("INTERRUPT RECEIVED (Ctrl+C)")
        self.logger.info("=" * 70)

        # Show progress summary
        progress = self.planner.get_progress()
        self.logger.info(f"Progress: {progress['completed']}/{progress['total']} tests ({progress['percentage']:.1f}%)")

        if self.accumulated_core_hours > 0 or self.saved_core_hours > 0:
            self.logger.info(f"Core-hours used: {self.accumulated_core_hours:.2f}")
            if self.saved_core_hours > 0:
                self.logger.info(f"Core-hours saved by cache: {self.saved_core_hours:.2f}")
            if self.max_core_hours:
                remaining = self.max_core_hours - self.accumulated_core_hours
                self.logger.info(f"Budget remaining: {remaining:.2f}/{self.max_core_hours:.2f} core-hours")

        if hasattr(self, 'benchmark_start_time') and self.benchmark_start_time:
            elapsed = datetime.now() - self.benchmark_start_time
            self.logger.info(f"Elapsed time: {elapsed}")

        self.logger.info("-" * 70)

        # Shut down thread pool if running
        if self._thread_pool is not None:
            self._thread_pool.shutdown(wait=False, cancel_futures=True)

        # Snapshot job IDs. Do not block on the lock: this handler runs on
        # the main thread and may have interrupted a frame that already holds
        # it (register_slurm_job), which would deadlock. A set snapshot
        # without the lock is safe under the GIL.
        acquired = self._jobs_lock.acquire(blocking=False)
        try:
            jobs_snapshot = list(self.submitted_job_ids)
        finally:
            if acquired:
                self._jobs_lock.release()

        if not jobs_snapshot:
            self.logger.info("No SLURM jobs to cancel")
            return

        self.logger.info(f"Canceling {len(jobs_snapshot)} submitted SLURM job(s)...")

        # Cancel all submitted jobs
        failed_cancellations = []
        # Get cancel command template from executor (handles command wrappers)
        cancel_cmd_template = getattr(self.executor, 'cmd_cancel', 'scancel {job_id}')

        for job_id in jobs_snapshot:
            try:
                self.logger.info(f"  Canceling job {job_id}...")
                # Format the command template with job_id
                cmd_str = cancel_cmd_template.format(job_id=job_id)
                cmd = shlex.split(cmd_str)
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=10
                )

                if result.returncode == 0:
                    self.logger.info(f"  ✓ Job {job_id} canceled")
                else:
                    # Job may have already completed, which is fine
                    if "Invalid job id specified" in result.stderr:
                        self.logger.debug(f"  Job {job_id} already completed or not found")
                    else:
                        self.logger.warning(f"  Failed to cancel job {job_id}: {result.stderr.strip()}")
                        failed_cancellations.append(job_id)

            except subprocess.TimeoutExpired:
                self.logger.warning(f"  Timeout canceling job {job_id}")
                failed_cancellations.append(job_id)
            except Exception as e:
                self.logger.warning(f"  Error canceling job {job_id}: {e}")
                failed_cancellations.append(job_id)

        if failed_cancellations:
            self.logger.warning(
                f"\nFailed to cancel {len(failed_cancellations)} job(s): {', '.join(failed_cancellations)}"
            )
            # Show template with placeholder for manual reference
            manual_cmd = cancel_cmd_template.replace('{job_id}', '<job_id>')
            self.logger.warning(f"You may need to cancel them manually with: {manual_cmd}")
        else:
            self.logger.info(f"\n✓ All {len(jobs_snapshot)} job(s) canceled successfully")

        self.logger.info("=" * 70)
        self.logger.info("Cleanup complete")

    def register_slurm_job(self, job_id: str):
        """Register a submitted SLURM job ID for cleanup on interrupt."""
        with self._jobs_lock:
            self.submitted_job_ids.add(job_id)
            count = len(self.submitted_job_ids)
        self.logger.debug(f"  [JobTracker] Registered SLURM job {job_id} (total tracked: {count})")

    def _validate_cached_metrics(self, cached_metrics: dict) -> bool:
        """
        Validate that cached metrics contain all expected metrics.

        Args:
            cached_metrics: Metrics from cache

        Returns:
            True if all expected metrics are present, False otherwise
        """
        if not self.expected_metrics:
            # No expected metrics defined, accept cache
            return True

        cached_metric_names = set(cached_metrics.keys())
        missing_metrics = self.expected_metrics - cached_metric_names

        if missing_metrics:
            self.logger.warning(
                f"  [Cache] INVALID: Cached result missing metrics: {sorted(missing_metrics)}. "
                f"Will re-execute to collect all metrics."
            )
            return False

        return True

    def _compute_cores(self, test) -> int:
        """Compute the number of cores for a test using cores_expr."""
        return self._compute_cores_from_vars(test.vars, test.execution_id)

    def _compute_cores_from_vars(self, vars_dict, execution_id=None) -> int:
        """Compute the number of cores from a vars dict using cores_expr."""
        try:
            cores_str = self.cores_template.render(**vars_dict)
            cores = int(eval(cores_str, {"__builtins__": {}}, {}))
            return max(1, cores)  # Ensure at least 1 core
        except UndefinedError as e:
            # A typo in cores_expr would otherwise silently degrade every
            # test to 1 core and neuter max_core_hours budget enforcement
            raise ValueError(
                f"cores_expr '{self.cores_expr}' references an undefined "
                f"variable: {e}. Budget accounting depends on this expression."
            ) from e
        except Exception as e:
            self.logger.warning(f"Failed to compute cores for test {execution_id}: {e}. Defaulting to 1.")
            return 1

    def _compute_core_hours(self, test) -> float:
        """
        Compute core-hours used by a test.

        Prefers duration_seconds from sysinfo (actual script execution time on compute node)
        over __job_start/__end timestamps. Falls back to __submission_time/__end if
        __job_start is not available (e.g., SLURM polling missed the transition).
        """
        duration_seconds = None

        # Try to get actual execution time from sysinfo (preferred - accurate execution time)
        sysinfo = test.metadata.get("__sysinfo")
        if sysinfo and "duration_seconds" in sysinfo:
            try:
                duration_seconds = float(sysinfo["duration_seconds"])
                self.logger.debug(
                    f"Using sysinfo duration_seconds ({duration_seconds:.1f}s) for test {test.execution_id}"
                )
            except (ValueError, TypeError):
                self.logger.debug(
                    f"Invalid sysinfo duration_seconds for test {test.execution_id}, falling back to timestamps"
                )

        # Fall back to __job_start/__end timestamps (actual job execution time)
        # If __job_start not available, fall back to __submission_time (includes queue wait)
        if duration_seconds is None:
            # Prefer __job_start (actual execution start) over __submission_time (includes queue wait)
            start = test.metadata.get("__job_start") or test.metadata.get("__submission_time")
            end = test.metadata.get("__end")

            if not start or not end:
                self.logger.debug(f"Missing timing info for test {test.execution_id}, cannot compute core-hours")
                return 0.0

            try:
                # Parse timestamps
                if isinstance(start, str):
                    start = datetime.fromisoformat(start)
                if isinstance(end, str):
                    end = datetime.fromisoformat(end)

                duration_seconds = (end - start).total_seconds()
                source = "__job_start" if test.metadata.get("__job_start") else "__submission_time"
                self.logger.debug(
                    f"Using {source}/__end timestamps ({duration_seconds:.1f}s) for test {test.execution_id}"
                )
            except Exception as e:
                self.logger.warning(f"Failed to parse timestamps for test {test.execution_id}: {e}")
                return 0.0

        try:
            # Compute hours
            duration_hours = duration_seconds / 3600.0

            # Get cores
            cores = self._compute_cores(test)

            # Compute core-hours
            core_hours = cores * duration_hours

            return core_hours

        except Exception as e:
            self.logger.warning(f"Failed to compute core-hours for test {test.execution_id}: {e}")
            return 0.0

    def _write_status_file(self, test, status: str = None) -> None:
        """
        Write execution status to a JSON file in the repetition folder.

        Creates __iops_status.json containing the execution status,
        any error message, and completion timestamp. This enables the
        'iops find' command to display and filter by execution status.

        The status file is written to the repetition folder (e.g., exec_0001/repetition_001/)
        so each repetition has its own status.

        Args:
            test: ExecutionInstance with metadata
            status: Optional status override (e.g., "RUNNING" before execution starts)
        """
        if test.execution_dir is None:
            self.logger.debug("Cannot write status file: execution_dir is None")
            return

        # Write status to the execution_dir (which is the repetition folder)
        status_file = test.execution_dir / STATUS_FILENAME

        # Use provided status or get from metadata
        final_status = status if status else test.metadata.get("__executor_status", "UNKNOWN")

        # Get duration from sysinfo (stored in metadata for both executed and cached results)
        # For executed: comes from __iops_sysinfo.json file read by _store_system_info()
        # For cached: comes from cached metadata which includes __sysinfo
        duration = None
        sysinfo = test.metadata.get("__sysinfo")
        if sysinfo and "duration_seconds" in sysinfo:
            duration = sysinfo.get("duration_seconds")

        # Get metrics if available (only for completed executions)
        metrics = None
        if final_status in ("SUCCEEDED", "FAILED", "ERROR"):
            raw_metrics = test.metadata.get("metrics", {})
            # Only include metrics that have non-None values
            if raw_metrics:
                metrics = {k: v for k, v in raw_metrics.items() if v is not None}
                if not metrics:
                    metrics = None

        status_data = {
            "status": final_status,
            "error": test.metadata.get("__error"),
            "end_time": test.metadata.get("__end"),
            "cached": test.metadata.get("__cached", False),
            "duration_seconds": duration,
            "metrics": metrics,
            # Timing for queue wait calculation (SLURM)
            "submission_time": test.metadata.get("__submission_time"),
            "job_start": test.metadata.get("__job_start"),
        }

        try:
            atomic_write_json(status_file, status_data, indent=2, default=str)
            self.logger.debug(f"  [Status] Wrote status file: {status_file} (status={final_status})")
        except Exception as e:
            self.logger.warning(f"Failed to write status file {status_file}: {e}")

        # Mirror into the run-root roll-up so watch/find can avoid folder scans.
        if self.status_rollup is not None:
            self.status_rollup.record(
                exec_key_for(test.execution_id), test.repetition, status_data
            )

    def _make_progress_bar(self, percentage: float, width: int = 30) -> str:
        """
        Create a visual progress bar.

        Args:
            percentage: Completion percentage (0-100)
            width: Width of the progress bar in characters

        Returns:
            Progress bar string like "[==============>           ]"
        """
        filled = int(width * percentage / 100)
        bar = "=" * filled + ">" * (1 if filled < width else 0)
        bar = bar.ljust(width)
        return f"[{bar}]"

    def _get_planner_stats(self) -> Optional[Dict[str, Any]]:
        """Get search space statistics from the planner."""
        if not self.planner:
            return None

        stats = {}

        # Total search space size (available on RandomPlanner and BayesianPlanner)
        if hasattr(self.planner, 'total_space_size'):
            stats['total_space_size'] = self.planner.total_space_size

        # For RandomPlanner: sampled size
        if hasattr(self.planner, 'sampled_size'):
            stats['sampled_size'] = self.planner.sampled_size

        # For BayesianPlanner: n_iterations
        if hasattr(self.planner, 'n_iterations'):
            stats['n_iterations'] = self.planner.n_iterations

        return stats if stats else None

    def _init_run_metadata(self):
        """Create the initial metadata file with all static (config-derived) fields.

        Called at the start of run() so that a usable metadata file exists even
        if the process is forcefully terminated mid-execution.
        """
        try:
            # Try to get hostname (best effort)
            hostname = None
            try:
                hostname = socket.gethostname()
            except Exception:
                pass

            # Render the output path from the config template
            try:
                output_template = Template(str(self.cfg.output.sink.path))
                rendered_output = output_template.render(workdir=str(self.cfg.benchmark.workdir))
                output_path = Path(rendered_output)
            except Exception:
                output_path = Path(self.cfg.output.sink.path)

            workdir = Path(self.cfg.benchmark.workdir)
            try:
                relative_output_path = str(output_path.relative_to(workdir))
            except ValueError:
                relative_output_path = str(output_path)

            metadata = {
                "iops_version": _get_iops_version(),
                "benchmark": {
                    "name": self.cfg.benchmark.name,
                    "description": self.cfg.benchmark.description or "",
                    "executor": self.cfg.benchmark.executor,
                    "repetitions": self.cfg.benchmark.repetitions,
                    "random_seed": self.cfg.benchmark.random_seed,
                    "timestamp": datetime.now().isoformat(),
                    "test_count": 0,
                    "report_vars": self.cfg.benchmark.report_vars,
                    "search_method": self.cfg.benchmark.search_method,
                    "bayesian_config": self.cfg.benchmark.bayesian_config,
                    "cores_expr": self.cfg.benchmark.cores_expr,
                    "max_core_hours": self.cfg.benchmark.max_core_hours,
                    "hostname": hostname,
                    "planner_stats": None,
                    "benchmark_start_time": self.benchmark_start_time.isoformat(),
                },
                "system_environment": {},
                "variables": {},
                "metrics": [],
                "output": {
                    "type": self.cfg.output.sink.type,
                    "path": relative_output_path,
                    "table": self.cfg.output.sink.table if self.cfg.output.sink.type == "sqlite" else None,
                },
                "command": {
                    "template": self.cfg.command.template,
                    "labels": self.cfg.command.labels or {},
                },
                "reporting": serialize_reporting_config(self.cfg.reporting),
            }

            # Add variable definitions
            for var_name, var_config in self.cfg.vars.items():
                var_info = {
                    "type": var_config.type,
                    "swept": var_config.sweep is not None,
                    "adaptive": var_config.adaptive is not None,
                    "escalate": var_config.escalate is not None,
                }
                if var_config.sweep:
                    var_info["sweep"] = {
                        "mode": var_config.sweep.mode,
                    }
                    if var_config.sweep.mode == "range":
                        var_info["sweep"]["start"] = var_config.sweep.start
                        var_info["sweep"]["end"] = var_config.sweep.end
                        var_info["sweep"]["step"] = var_config.sweep.step
                    elif var_config.sweep.mode == "list":
                        var_info["sweep"]["values"] = var_config.sweep.values

                if var_config.adaptive:
                    var_info["adaptive"] = {
                        "initial": var_config.adaptive.initial,
                        "stop_when": var_config.adaptive.stop_when,
                        "direction": var_config.adaptive.direction,
                    }
                    if var_config.adaptive.factor is not None:
                        var_info["adaptive"]["factor"] = var_config.adaptive.factor
                    if var_config.adaptive.increment is not None:
                        var_info["adaptive"]["increment"] = var_config.adaptive.increment
                    if var_config.adaptive.step_expr is not None:
                        var_info["adaptive"]["step_expr"] = var_config.adaptive.step_expr
                    if var_config.adaptive.max_iterations is not None:
                        var_info["adaptive"]["max_iterations"] = var_config.adaptive.max_iterations

                if var_config.escalate:
                    var_info["escalate"] = {
                        "values": var_config.escalate.values,
                    }

                if var_config.expr:
                    var_info["expr"] = var_config.expr

                metadata["variables"][var_name] = var_info

            # Add metric definitions from scripts
            for script in self.cfg.scripts:
                if script.parser and script.parser.metrics:
                    for metric in script.parser.metrics:
                        metadata["metrics"].append({
                            "name": metric.name,
                            "script": script.name,
                        })

            # Save to file
            metadata_path = self.cfg.benchmark.workdir / METADATA_FILENAME
            atomic_write_json(metadata_path, metadata, indent=2, default=self._json_serialize_helper)

            self.logger.debug(f"Initialized runtime metadata: {metadata_path}")

            # Copy the original input YAML config file to the run folder
            config_file = getattr(self.args, 'config_file', None)
            if config_file and Path(config_file).is_file():
                config_copy_path = self.cfg.benchmark.workdir / CONFIG_COPY_FILENAME
                shutil.copy2(config_file, config_copy_path)
                self.logger.debug(f"Saved config copy to: {config_copy_path}")

        except Exception as e:
            self.logger.warning(f"Failed to initialize runtime metadata: {e}")

    def _update_run_metadata(self, test_count: int = 0, benchmark_end_time: Optional[datetime] = None, planner_stats: Optional[Dict[str, Any]] = None, adaptive_results: Optional[Dict[str, Any]] = None):
        """Update the metadata file with dynamic execution results.

        Reads the existing metadata file created by _init_run_metadata() and
        merges in timing, test count, planner stats, system info, and the
        resolved output path.
        """
        try:
            metadata_path = self.cfg.benchmark.workdir / METADATA_FILENAME
            if not metadata_path.exists():
                self.logger.warning("Metadata file not found for update, skipping")
                return

            with open(metadata_path, 'r') as f:
                metadata = json.load(f)

            # Update timing
            if benchmark_end_time:
                total_runtime_seconds = (benchmark_end_time - self.benchmark_start_time).total_seconds()
                metadata["benchmark"]["benchmark_end_time"] = benchmark_end_time.isoformat()
                metadata["benchmark"]["total_runtime_seconds"] = total_runtime_seconds

            # Update execution counts and stats
            metadata["benchmark"]["test_count"] = test_count
            metadata["benchmark"]["planner_stats"] = planner_stats

            # Update system environment from collected system info
            metadata["system_environment"] = self._aggregate_system_info()

            # Update output path with the actual resolved path (if available)
            if self.actual_output_path:
                output_path = Path(self.actual_output_path)
                workdir = Path(self.cfg.benchmark.workdir)
                try:
                    metadata["output"]["path"] = str(output_path.relative_to(workdir))
                except ValueError:
                    metadata["output"]["path"] = str(output_path)

            if adaptive_results:
                metadata["adaptive_results"] = adaptive_results

            atomic_write_json(metadata_path, metadata, indent=2, default=self._json_serialize_helper)

            self.logger.debug(f"Updated runtime metadata: {metadata_path}")

        except Exception as e:
            self.logger.warning(f"Failed to update runtime metadata: {e}")

    @staticmethod
    def _json_serialize_helper(obj):
        """Helper to serialize numpy/pandas types and dataclasses to JSON."""
        import dataclasses
        import numpy as np
        import pandas as pd

        # Handle dataclasses (like BayesianConfig, RandomSamplingConfig)
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return dataclasses.asdict(obj)

        # Handle numpy types
        if isinstance(obj, (np.integer, np.int64, np.int32)):
            return int(obj)
        elif isinstance(obj, (np.floating, np.float64, np.float32)):
            return float(obj)
        elif isinstance(obj, np.ndarray):
            return obj.tolist()
        # Handle pandas types
        elif isinstance(obj, (pd.Int64Dtype, pd.Int32Dtype)):
            return int(obj)
        elif hasattr(obj, 'item'):  # numpy scalar
            return obj.item()
        elif hasattr(obj, 'tolist'):  # numpy array-like
            return obj.tolist()

        # Fall back to string representation
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

    def _generate_report(self) -> Optional[Path]:
        """Generate HTML report after execution completes. Returns its path, or None on failure."""
        try:
            from iops.reporting.report_generator import ReportGenerator

            self.logger.info("=" * 70)
            self.logger.info("Generating HTML report...")
            self.logger.info("=" * 70)

            # Determine output path
            output_dir = self.cfg.reporting.output_dir or self.cfg.benchmark.workdir
            output_filename = self.cfg.reporting.output_filename
            output_path = Path(output_dir) / output_filename

            # Create report generator
            generator = ReportGenerator(
                workdir=self.cfg.benchmark.workdir,
                report_config=self.cfg.reporting
            )
            generator.load_metadata()
            generator.load_results()
            report_path = generator.generate_report(output_path=output_path)

            self.logger.info(f"✓ Report generated: {report_path}")
            self.logger.info("=" * 70)
            return Path(report_path)

        except Exception as e:
            self.logger.warning(f"Failed to generate report: {e}")
            self.logger.warning("You can manually generate the report later using:")
            self.logger.warning(f"  iops report {self.cfg.benchmark.workdir}")
            return None

    def _cleanup_remaining_jobs(self) -> None:
        """
        Cancel any remaining SLURM jobs at the end of a run.

        This is primarily needed for single-allocation mode where the allocation
        job stays alive (sleeping) until explicitly cancelled. It's also a safety
        measure to clean up any jobs that might still be tracked.
        """
        if not self.submitted_job_ids:
            return

        self.logger.info(f"Cleaning up {len(self.submitted_job_ids)} remaining SLURM job(s)...")

        # Get cancel command template from executor (handles command wrappers)
        cancel_cmd_template = getattr(self.executor, 'cmd_cancel', 'scancel {job_id}')

        for job_id in list(self.submitted_job_ids):
            try:
                cmd_str = cancel_cmd_template.format(job_id=job_id)
                cmd = shlex.split(cmd_str)
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=10
                )

                if result.returncode == 0:
                    self.logger.debug(f"  Cancelled job {job_id}")
                else:
                    # Job may have already completed, which is fine
                    if "Invalid job id specified" in result.stderr:
                        self.logger.debug(f"  Job {job_id} already completed or not found")
                    else:
                        self.logger.warning(f"  Failed to cancel job {job_id}: {result.stderr.strip()}")

                with self._jobs_lock:
                    self.submitted_job_ids.discard(job_id)

            except subprocess.TimeoutExpired:
                self.logger.warning(f"  Timeout cancelling job {job_id}")
            except Exception as e:
                self.logger.warning(f"  Error cancelling job {job_id}: {e}")

    def run_dry(self):
        """
        Dry-run mode: Preview execution plan without running tests.
        Generates all scripts and creates detailed analysis report.
        """
        self.logger.info("=" * 70)
        self.logger.info(f"DRY-RUN MODE: {self.cfg.benchmark.name}")
        self.logger.info("=" * 70)
        self.logger.info("")
        self.logger.info("This mode will:")
        self.logger.info("  ✓ Generate all execution scripts")
        self.logger.info("  ✓ Calculate core-hours estimates")
        self.logger.info("  ✓ Create analysis report")
        self.logger.info("  ✗ NOT execute any tests")
        self.logger.info("")

        # Report constraints if configured
        if self.cfg.constraints:
            self.logger.info("=" * 70)
            self.logger.info("CONSTRAINTS CONFIGURED:")
            self.logger.info("=" * 70)
            for constraint in self.cfg.constraints:
                self.logger.info(f"  • {constraint.name}")
                self.logger.info(f"    Rule: {constraint.rule}")
                self.logger.info(f"    Policy: {constraint.violation_policy}")
                if constraint.description:
                    self.logger.info(f"    Description: {constraint.description}")
                self.logger.info("")
            self.logger.info("Note: Invalid parameter combinations will be filtered during matrix generation.")
            self.logger.info("")

        # Report hooks if configured (they never fire in dry-run mode)
        if self.cfg.hooks:
            self.logger.info("=" * 70)
            self.logger.info("HOOKS CONFIGURED (not fired in dry-run):")
            self.logger.info("=" * 70)
            for hook in self.cfg.hooks:
                self.logger.info(f"  • {hook.name}: {describe_hook_trigger(hook)}")
                self.logger.info(f"    Command: {hook.command.strip()}")
            if getattr(self.args, 'no_hooks', False) is True:
                self.logger.info("Note: --no-hooks is set, so they would not fire in a real run either.")
            self.logger.info("Test them with: iops hooks test <config>")
            self.logger.info("")

        # Generate all test scripts using the planner
        # Note: The planner reuses the same test object for each repetition,
        # so we capture (test_ref, repetition, vars_snapshot) at collection time
        self.logger.info("Generating execution scripts...")
        all_executions = []  # List of (test, repetition, vars_dict) tuples

        while True:
            test = self.planner.next_test()
            if test is None:
                break
            # Capture current state: id, repetition and vars snapshot
            # (planners may reuse and mutate the same test object across
            # repetitions and iterations)
            all_executions.append((test.execution_id, test.repetition, dict(test.vars)))

        total_executions = len(all_executions)
        # Count unique tests (unique execution_ids)
        unique_test_ids = set(eid for eid, _, _ in all_executions)
        num_unique_tests = len(unique_test_ids)
        repetitions = self.cfg.benchmark.repetitions

        self.logger.info(f"✓ Generated {total_executions} scripts ({num_unique_tests} tests × {repetitions} repetitions)")
        self.logger.info(f"  Output directory: {self.cfg.benchmark.workdir}")
        self.logger.info("")

        # Check cache for each execution if --use-cache is enabled
        # Store full cached results to access actual duration
        cached_results = {}  # Dict of (execution_id, repetition) -> cached_result
        if self.cache and self.use_cache_reads:
            self.logger.info("Checking cache for existing results...")
            for execution_id, repetition, vars_snapshot in all_executions:
                cached_result = self.cache.get_cached_result(
                    params=vars_snapshot,
                    repetition=repetition,
                )
                if cached_result and self._validate_cached_metrics(cached_result['metrics']):
                    cached_results[(execution_id, repetition)] = cached_result

            cached_count = len(cached_results)
            # Count how many unique tests have all repetitions cached
            cached_test_ids = set(eid for eid, _ in cached_results.keys())
            fully_cached_tests = sum(
                1 for tid in unique_test_ids
                if all((tid, rep) in cached_results for rep in range(1, repetitions + 1))
            )
            self.logger.info(f"✓ Cache check complete:")
            self.logger.info(f"    {cached_count}/{total_executions} executions cached")
            self.logger.info(f"    {fully_cached_tests}/{num_unique_tests} tests fully cached (all {repetitions} repetitions)")
            self.logger.info("")

        # Compute cores and core-hours for each execution
        cores_list = []
        core_hours_list = []
        # Separate lists for executions that will actually run (not cached)
        exec_cores_list = []
        exec_core_hours_list = []
        # Track cached core-hours using actual durations
        cached_core_hours_list = []
        execution_details = []

        for execution_id, repetition, vars_snapshot in all_executions:
            cores = self._compute_cores_from_vars(vars_snapshot, execution_id)
            cores_list.append(cores)
            cache_key = (execution_id, repetition)
            cached_result = cached_results.get(cache_key)
            is_cached = cached_result is not None

            # For cached executions, try to use actual duration from cache metadata
            if is_cached:
                # Extract duration from cached metadata (sysinfo or timestamps)
                cached_meta = cached_result.get('metadata', {})
                cached_sysinfo = cached_meta.get('__sysinfo', {})
                cached_duration = cached_sysinfo.get('duration_seconds')

                # Fall back to timestamps if sysinfo not available
                if cached_duration is None:
                    job_start = cached_meta.get('__job_start') or cached_meta.get('__submission_time')
                    end_time = cached_meta.get('__end')
                    if job_start and end_time:
                        try:
                            start_dt = datetime.fromisoformat(job_start.replace('Z', '+00:00')) if isinstance(job_start, str) else job_start
                            end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00')) if isinstance(end_time, str) else end_time
                            cached_duration = (end_dt - start_dt).total_seconds()
                        except (ValueError, TypeError):
                            cached_duration = None

                if cached_duration is not None:
                    time_hours = cached_duration / 3600.0
                    core_hours = cores * time_hours
                    cached_core_hours_list.append(core_hours)
                    core_hours_list.append(core_hours)
                elif self.estimated_time_seconds:
                    # Fall back to estimate if no actual duration available
                    time_hours = self.estimated_time_seconds / 3600.0
                    core_hours = cores * time_hours
                    cached_core_hours_list.append(core_hours)
                    core_hours_list.append(core_hours)
            else:
                # Non-cached executions use estimated time
                if self.estimated_time_seconds:
                    time_hours = self.estimated_time_seconds / 3600.0
                    core_hours = cores * time_hours
                    core_hours_list.append(core_hours)
                    exec_core_hours_list.append(core_hours)
                exec_cores_list.append(cores)

            execution_details.append({
                'execution_id': execution_id,
                'repetition': repetition,
                'cores': cores,
                'vars': vars_snapshot,
                'cached': is_cached
            })

        # Statistics
        self.logger.info("\n" + "=" * 70)
        self.logger.info("EXECUTION PLAN SUMMARY")
        self.logger.info("=" * 70)

        # Basic counts
        self.logger.info(f"\nExecution Plan:")
        self.logger.info(f"  Unique tests: {num_unique_tests}")
        self.logger.info(f"  Repetitions per test: {repetitions}")
        self.logger.info(f"  Total executions: {total_executions}")

        # Cache summary (if cache checking was performed)
        if cached_results:
            cached_count = len(cached_results)
            to_execute_count = total_executions - cached_count
            cache_hit_rate = (cached_count / total_executions * 100) if total_executions > 0 else 0
            self.logger.info(f"\nCache Status (--use-cache enabled):")
            self.logger.info(f"  Cached executions (will skip): {cached_count} ({cache_hit_rate:.1f}%)")
            self.logger.info(f"  Executions to run: {to_execute_count}")

        # Cores statistics
        min_cores = min(cores_list)
        max_cores = max(cores_list)
        avg_cores = sum(cores_list) / len(cores_list)
        total_cores = sum(cores_list)

        self.logger.info(f"\nCore Configuration:")
        self.logger.info(f"  Cores expression: {self.cores_expr}")
        self.logger.info(f"  Min cores per execution: {min_cores}")
        self.logger.info(f"  Max cores per execution: {max_cores}")
        self.logger.info(f"  Avg cores per execution: {avg_cores:.1f}")

        # Core-hours estimation/calculation
        # We can report core-hours if we have either:
        # 1. An estimated time for non-cached tests, or
        # 2. Actual durations from cached tests
        has_core_hours_data = core_hours_list or cached_core_hours_list

        if has_core_hours_data:
            # If we have cached tests with actual durations, report on savings
            if cached_results and cached_core_hours_list:
                cached_total_core_hours = sum(cached_core_hours_list)
                self.logger.info(f"\nCache Savings (from {len(cached_results)} cached executions):")
                self.logger.info(f"  Core-hours saved: {cached_total_core_hours:.2f} (using actual recorded durations)")

            # Report on executions to run (only if we have an estimate)
            can_estimate_budget = False
            if self.estimated_time_seconds and exec_core_hours_list:
                exec_total_core_hours = sum(exec_core_hours_list)
                exec_count = len(exec_core_hours_list)
                exec_avg_core_hours = exec_total_core_hours / exec_count if exec_count > 0 else 0
                can_estimate_budget = True

                self.logger.info(f"\nEstimated Core-Hours (for {exec_count} executions to run):")
                self.logger.info(f"  Estimated time per execution: {self.estimated_time_seconds:.1f} seconds ({self.estimated_time_seconds/60:.1f} minutes)")
                self.logger.info(f"  Total core-hours: {exec_total_core_hours:.2f}")
            elif self.estimated_time_seconds and not cached_results:
                # No cache - all executions will run
                total_core_hours = sum(core_hours_list)
                min_core_hours = min(core_hours_list)
                max_core_hours = max(core_hours_list)
                avg_core_hours = total_core_hours / len(core_hours_list)
                can_estimate_budget = True

                self.logger.info(f"\nEstimated Core-Hours (all {total_executions} executions):")
                self.logger.info(f"  Estimated time per execution: {self.estimated_time_seconds:.1f} seconds ({self.estimated_time_seconds/60:.1f} minutes)")
                self.logger.info(f"  Min core-hours: {min_core_hours:.4f}")
                self.logger.info(f"  Max core-hours: {max_core_hours:.4f}")
                self.logger.info(f"  Avg core-hours: {avg_core_hours:.4f}")
                self.logger.info(f"  Total core-hours: {total_core_hours:.2f}")
                exec_total_core_hours = total_core_hours
                exec_count = total_executions
            elif len(cached_results) == total_executions:
                # All executions are cached
                exec_total_core_hours = 0
                exec_count = 0
                can_estimate_budget = True
                self.logger.info(f"\nAll {total_executions} executions are cached - nothing to run")
            else:
                # We have executions to run but no time estimate - can't calculate their core-hours
                exec_total_core_hours = None
                exec_count = total_executions - len(cached_results)
                can_estimate_budget = False

            # Estimated wall-clock time (assuming sequential execution)
            if self.estimated_time_seconds and exec_count > 0:
                exec_time_seconds = exec_count * self.estimated_time_seconds
                exec_time_hours = exec_time_seconds / 3600.0
                self.logger.info(f"\nEstimated Wall-Clock Time (sequential):")
                if cached_results:
                    self.logger.info(f"  Total (to run): {exec_time_hours:.2f} hours ({exec_time_hours/24:.2f} days)")
                else:
                    self.logger.info(f"  Total: {exec_time_hours:.2f} hours ({exec_time_hours/24:.2f} days)")

            # Budget comparison (use actual execution cost when cache is enabled)
            if self.max_core_hours:
                self.logger.info(f"\nBudget Analysis:")
                self.logger.info(f"  Budget limit: {self.max_core_hours:.2f} core-hours")

                if can_estimate_budget and exec_total_core_hours is not None:
                    budget_ratio = (exec_total_core_hours / self.max_core_hours) * 100
                    remaining = self.max_core_hours - exec_total_core_hours

                    if cached_results:
                        self.logger.info(f"  Estimated usage (with cache): {exec_total_core_hours:.2f} core-hours ({budget_ratio:.1f}%)")
                    else:
                        self.logger.info(f"  Estimated usage: {exec_total_core_hours:.2f} core-hours ({budget_ratio:.1f}%)")

                    if exec_total_core_hours > self.max_core_hours:
                        excess = exec_total_core_hours - self.max_core_hours
                        exec_avg = exec_total_core_hours / exec_count if exec_count > 0 else 0
                        executions_that_fit = int((self.max_core_hours / exec_avg)) if exec_avg > 0 else 0
                        self.logger.warning(f"  ⚠️  BUDGET EXCEEDED by {excess:.2f} core-hours!")
                        self.logger.warning(f"  ⚠️  Only ~{executions_that_fit} executions will complete before budget limit")
                    else:
                        self.logger.info(f"  ✓ Remaining budget: {remaining:.2f} core-hours")
                else:
                    # Can't estimate - have executions to run but no time estimate
                    self.logger.info(f"  ⚠️  Cannot estimate usage: {exec_count} executions to run but no --time-estimate provided")

        if not has_core_hours_data and not self.estimated_time_seconds:
            self.logger.info(f"\nCore-Hours Estimation:")
            self.logger.info(f"  ℹ️  No time estimate provided. Use --time-estimate <seconds> or set")
            self.logger.info(f"     benchmark.estimated_time_seconds in config for core-hours estimation.")

        # Multiple scenario analysis
        if len(self.estimated_time_scenarios) > 1:
            self.logger.info(f"\n" + "=" * 70)
            scenario_label = "SCENARIO ANALYSIS"
            if cached_results:
                scenario_label += " (excluding cached executions)"
            self.logger.info(f"{scenario_label} ({len(self.estimated_time_scenarios)} time estimates)")
            self.logger.info("=" * 70)

            # Use exec_cores_list if cache is enabled, otherwise use all cores
            scenario_cores = exec_cores_list if cached_results else cores_list
            scenario_exec_count = len(scenario_cores) if cached_results else total_executions

            scenario_results = []
            for time_est in self.estimated_time_scenarios:
                time_hours = time_est / 3600.0
                total_ch = sum([cores * time_hours for cores in scenario_cores]) if scenario_cores else 0
                total_time_hrs = (scenario_exec_count * time_est) / 3600.0

                scenario_results.append({
                    'time_seconds': time_est,
                    'total_core_hours': total_ch,
                    'total_time_hours': total_time_hrs,
                    'budget_ratio': (total_ch / self.max_core_hours * 100) if self.max_core_hours else None,
                    'executions_that_fit': int((self.max_core_hours / (total_ch/scenario_exec_count))) if self.max_core_hours and scenario_exec_count > 0 and total_ch > 0 else scenario_exec_count
                })

            self.logger.info(f"\n{'Time/Exec':<15} {'Core-Hours':<15} {'Wall-Clock':<15} {'Budget %':<12} {'Execs Fit':<12}")
            self.logger.info("-" * 70)
            for sc in scenario_results:
                time_str = f"{sc['time_seconds']:.0f}s ({sc['time_seconds']/60:.1f}m)"
                ch_str = f"{sc['total_core_hours']:.2f}"
                wall_str = f"{sc['total_time_hours']:.2f}h"
                budget_str = f"{sc['budget_ratio']:.1f}%" if sc['budget_ratio'] else "N/A"
                fit_str = f"{sc['executions_that_fit']}/{scenario_exec_count}"

                self.logger.info(f"{time_str:<15} {ch_str:<15} {wall_str:<15} {budget_str:<12} {fit_str:<12}")

        # Generate detailed report file
        report_path = self.cfg.benchmark.workdir / "dry-run-report.txt"
        self.logger.info(f"\n" + "=" * 70)
        self.logger.info("GENERATING REPORT")
        self.logger.info("=" * 70)

        with open(report_path, "w") as f:
            f.write("=" * 70 + "\n")
            f.write(f"IOPS DRY-RUN ANALYSIS REPORT\n")
            f.write(f"Benchmark: {self.cfg.benchmark.name}\n")
            f.write(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write("=" * 70 + "\n\n")

            # Execution Summary
            f.write("EXECUTION SUMMARY\n")
            f.write("-" * 70 + "\n")
            f.write(f"Unique tests: {num_unique_tests}\n")
            f.write(f"Repetitions per test: {repetitions}\n")
            f.write(f"Total executions: {total_executions}\n")
            if cached_results:
                executions_to_run = total_executions - len(cached_results)
                f.write(f"Cached executions (will skip): {len(cached_results)}\n")
                if executions_to_run > 0:
                    f.write(f"Executions to run: {executions_to_run}\n")
                else:
                    f.write(f"All executions cached - nothing to run\n")
            f.write(f"Scripts location: {self.cfg.benchmark.workdir}\n")
            f.write(f"Executor: {self.cfg.benchmark.executor}\n")
            f.write("\n")

            # Core Configuration
            f.write("CORE CONFIGURATION\n")
            f.write("-" * 70 + "\n")
            f.write(f"Cores expression: {self.cores_expr}\n")
            f.write(f"Min cores per execution: {min_cores}\n")
            f.write(f"Max cores per execution: {max_cores}\n")
            f.write(f"Avg cores per execution: {avg_cores:.1f}\n")
            f.write("\n")

            # Cache Savings (if cache is enabled and has actual durations)
            if cached_results and cached_core_hours_list:
                f.write("CACHE SAVINGS\n")
                f.write("-" * 70 + "\n")
                cached_total_core_hours = sum(cached_core_hours_list)
                f.write(f"Cached executions: {len(cached_results)}\n")
                f.write(f"Core-hours saved: {cached_total_core_hours:.2f} (using actual recorded durations)\n")
                f.write("\n")

            # Scenario Analysis (uses cache-aware values if --use-cache is enabled)
            if self.estimated_time_scenarios:
                f.write("SCENARIO ANALYSIS")
                if cached_results:
                    f.write(" (excluding cached executions)")
                f.write("\n")
                f.write("-" * 70 + "\n")

                # Use cache-aware lists
                report_cores = exec_cores_list if cached_results else cores_list
                report_exec_count = len(report_cores) if cached_results else total_executions

                for i, time_est in enumerate(self.estimated_time_scenarios, 1):
                    time_hours = time_est / 3600.0
                    total_ch = sum([cores * time_hours for cores in report_cores]) if report_cores else 0
                    total_time_hrs = (report_exec_count * time_est) / 3600.0

                    f.write(f"\nScenario {i}: {time_est:.0f} seconds ({time_est/60:.1f} minutes) per execution\n")
                    f.write(f"  Executions to run: {report_exec_count}\n")
                    f.write(f"  Total core-hours: {total_ch:.2f}\n")
                    f.write(f"  Wall-clock time: {total_time_hrs:.2f} hours ({total_time_hrs/24:.2f} days)\n")

                    if self.max_core_hours:
                        budget_ratio = (total_ch / self.max_core_hours) * 100 if total_ch > 0 else 0
                        f.write(f"  Budget usage: {budget_ratio:.1f}%\n")
                        if total_ch > self.max_core_hours:
                            excess = total_ch - self.max_core_hours
                            execs_fit = int((self.max_core_hours / (total_ch/report_exec_count))) if report_exec_count > 0 and total_ch > 0 else 0
                            f.write(f"  ⚠️  EXCEEDS BUDGET by {excess:.2f} core-hours\n")
                            f.write(f"  ⚠️  Only ~{execs_fit} executions will complete\n")
                        else:
                            remaining = self.max_core_hours - total_ch
                            f.write(f"  ✓ Within budget (remaining: {remaining:.2f} core-hours)\n")
                f.write("\n")

        self.logger.info(f"✓ Report saved to: {report_path}")

        # Save runtime metadata for report generation
        self.benchmark_start_time = datetime.now()
        self._init_run_metadata()
        self._update_run_metadata(test_count=total_executions, planner_stats=self._get_planner_stats())

        self.logger.info("\n" + "=" * 70)
        self.logger.info("DRY-RUN COMPLETE - Nothing was executed")
        self.logger.info(f"  • {num_unique_tests} unique tests × {repetitions} repetitions = {total_executions} executions")
        if cached_results:
            executions_to_run = total_executions - len(cached_results)
            self.logger.info(f"  • {len(cached_results)} executions cached (will be skipped with --use-cache)")
            if executions_to_run > 0:
                self.logger.info(f"  • {executions_to_run} executions to run")
            else:
                self.logger.info(f"  • All executions cached - nothing to run")
        self.logger.info(f"  • Report: {report_path}")
        self.logger.info(f"  • Metadata: {self.cfg.benchmark.workdir / METADATA_FILENAME}")
        self.logger.info("=" * 70)

    # ------------------------------------------------------------------ #
    # Cache check helper (used by both sequential and parallel paths)
    # ------------------------------------------------------------------ #

    def _try_cache_read(self, test) -> bool:
        """
        Try to load test result from cache.

        Returns True if cache hit (test metadata populated), False otherwise.
        """
        if not (self.cache and self.use_cache_reads):
            return False

        cached_result = self.cache.get_cached_result(
            params=test.vars,
            repetition=test.repetition,
        )

        if cached_result:
            if not self._validate_cached_metrics(cached_result['metrics']):
                self.cache_misses += 1
                self.logger.debug(f"  [Cache] MISS: Cached result missing required metrics")
                return False

            if papi_active(self.cfg.benchmark.probes) and not cache_entry_matches(
                    test, cached_result['metrics'], cached_result['metadata']):
                self.cache_misses += 1
                self.logger.debug(
                    "  [Cache] MISS: Cached result has no PAPI counters for the current "
                    "probes.papi events"
                )
                return False

            self.cache_hits += 1
            test.metadata.update(cached_result['metadata'])
            test.metadata['metrics'] = cached_result['metrics']
            test.metadata['__cached'] = True
            test.metadata['__cached_at'] = cached_result['cached_at']

            metrics_preview = ", ".join(list(cached_result['metrics'].keys())[:3])
            if len(cached_result['metrics']) > 3:
                metrics_preview += f" (+{len(cached_result['metrics'])-3} more)"

            self.logger.debug(
                f"  [Cache] HIT: Loaded from cache (cached_at={cached_result['cached_at']}) "
                f"metrics=[{metrics_preview}]"
            )
            return True
        else:
            self.cache_misses += 1
            self.logger.debug(f"  [Cache] MISS: Will execute and cache result")
            return False

    def _execute_and_cache(self, test) -> None:
        """
        Submit test to executor, wait for completion, and store in cache.

        This is the unit of work that runs in a thread during parallel execution.
        For sequential execution, it is called directly from the main thread.
        """
        # Write initial status before execution starts
        probes = self.cfg.benchmark.probes
        execution_index = probes.execution_index if probes else self.cfg.benchmark.track_executions
        if execution_index:
            self._write_status_file(test, status=self.executor.INITIAL_STATUS)

        # Announce the execution before submission so the user can correlate it
        # with the executor's submission output (e.g. the SLURM job id).
        self.logger.info(
            f"Submitting {test.execution_id} (rep {test.repetition}/{test.repetitions})"
        )

        self.executor.submit(test)
        self.executor.wait_and_collect(test)

        # Store in cache if configured and execution succeeded
        if self.cache and test.metadata.get("__executor_status") == self.executor.STATUS_SUCCEEDED:
            with self._cache_lock:
                self.cache.store_result(
                    params=test.vars,
                    repetition=test.repetition,
                    metrics=test.metadata.get('metrics', {}),
                    metadata={
                        k: v for k, v in test.metadata.items()
                        if k not in ['metrics']
                    },
                )

    def _process_completed(self, test, test_number: int, used_cache: bool) -> bool:
        """
        Post-completion processing for a test (always runs in main thread).

        Returns True if execution should stop (fail-fast triggered).
        """
        # Write status file for 'iops find' command
        probes = self.cfg.benchmark.probes
        execution_index = probes.execution_index if probes else self.cfg.benchmark.track_executions
        if execution_index:
            self._write_status_file(test)

        # Register PAPI metric names (executed and cached tests alike)
        if papi_active(self.cfg.benchmark.probes):
            papi_names = [
                k for k, v in (test.metadata.get("metrics") or {}).items()
                if k.startswith("papi_") and v is not None
            ]
            if papi_names:
                self._register_papi_metrics(papi_names)

        # Log test summary
        status = test.metadata.get("__executor_status", "UNKNOWN")
        cache_marker = "[CACHED]" if used_cache else "[EXECUTED]"

        self.logger.debug(
            f"  [Result] Status={status} cached={used_cache} "
            f"metrics_count={len(test.metadata.get('metrics', {}))}"
        )

        if self.args.log_level.upper() == 'DEBUG' and not used_cache:
            self.logger.debug("-" * 80)
            self.logger.debug(test.describe())
            self.logger.debug("-" * 80)

        if self.args.log_level.upper() != 'DEBUG':
            metrics_str = ""
            if test.metadata.get('metrics'):
                metrics = test.metadata['metrics']
                metrics_preview = ", ".join([f"{k}={v}" for k, v in list(metrics.items())[:3]])
                if len(metrics) > 3:
                    metrics_preview += f", ... ({len(metrics)} total)"
                metrics_str = f" | {metrics_preview}"

            self.logger.info(
                f"[{test_number:3d}] {test.execution_id} (rep {test.repetition}/{test.repetitions}) "
                f"→ {status} {cache_marker}{metrics_str}"
            )

        # Track core-hours
        core_hours_used = self._compute_core_hours(test)
        with self._budget_lock:
            if used_cache:
                self.saved_core_hours += core_hours_used
            else:
                self.accumulated_core_hours += core_hours_used

        self._record_hook_status(status)

        # Check for fail-fast mode
        if getattr(self.args, 'fail_fast', False) and status in ("FAILED", "ERROR"):
            self.stop_reason = "fail_fast"
            self.logger.error("=" * 70)
            self.logger.error(f"Test failed and --fail-fast is enabled. Stopping execution.")
            self.logger.error("=" * 70)
            with self._writer_lock:
                save_test_execution(test)
            self._track_system_info(test)
            self.planner.record_completed_test(test)
            self.completed_tests.append(test)
            return True  # signal stop

        # Stop if the first executed test lacks results the configuration asked for
        problems = self._first_result_problems(test, used_cache)
        if problems:
            self.stop_reason = "missing_results"
            self.logger.error("=" * 70)
            self.logger.error(
                f"The first test that ran ({test.execution_id}, rep {test.repetition}) "
                "did not produce the results the configuration asked for:"
            )
            for problem in problems:
                self.logger.error(f"  - {problem}")
            self.logger.error(
                "Stopping the run so it does not go on without them. "
                f"Test folder: {test.execution_dir}"
            )
            self.logger.error("=" * 70)
            with self._writer_lock:
                save_test_execution(test)
            self._track_system_info(test)
            self.planner.record_completed_test(test)
            self.completed_tests.append(test)
            # Jobs already submitted would only produce more of the same: cancel
            # them now, so the run does not wait for them to finish.
            self._cleanup_remaining_jobs()
            return True  # signal stop

        # Save result
        with self._writer_lock:
            save_test_execution(test)

        self._track_system_info(test)

        if self.actual_output_path is None:
            self.actual_output_path = getattr(test, "output_path", None)

        self.planner.record_completed_test(test)
        self.completed_tests.append(test)

        return False  # continue

    def _first_result_problems(self, test, used_cache: bool) -> List[str]:
        """What the first executed, successful test is missing; empty if nothing.

        Checked once per run, on the first test that ran (not a cache hit) and
        succeeded: a failed test says nothing about these results. Covers what
        only shows up at runtime (on Slurm, on the compute nodes): PAPI counters
        and the Bayesian objective metric. Without this a run would go on to
        the end without them.
        """
        if self._first_result_checked or used_cache:
            return []
        if test.metadata.get("__executor_status") != self.executor.STATUS_SUCCEEDED:
            return []
        self._first_result_checked = True

        problems = []
        disable_hint = "set benchmark.probes.papi.enabled: false to run without counters"
        if papi_active(self.cfg.benchmark.probes):
            papi_meta = test.metadata.get("__papi")
            out_dir = Path(test.execution_dir) / PAPI_DIRNAME / "papi_hl_output"
            if not isinstance(papi_meta, dict):
                problems.append(
                    f"PAPI: no counters collected from {out_dir} (see the [PAPI] warning "
                    "above). Check that PAPI is available on the nodes and that the "
                    "application uses the PAPI high-level API or the Kokkos Tools "
                    f"connector (KOKKOS_TOOLS_LIBS), or {disable_hint}."
                )
            elif not papi_meta.get("ranks_reported"):
                problems.append(
                    f"PAPI: no rank file in {out_dir} could be read "
                    f"(skipped: {papi_meta.get('skipped_files')}). Check the PAPI version "
                    f"and the warnings above, or {disable_hint}."
                )
            else:
                if papi_meta.get("missing_events"):
                    problems.append(
                        f"PAPI: event(s) {papi_meta['missing_events']} were not counted. "
                        "PAPI drops an event it cannot add: check the PAPI-HL messages "
                        "in the test's output and papi_avail on a compute node, or "
                        "remove the event."
                    )
                if papi_meta.get("missing_regions"):
                    problems.append(
                        f"PAPI: region(s) {papi_meta['missing_regions']} from "
                        "probes.papi.regions were not reported by any rank. Check the "
                        "region names (see the warning above for the regions seen)."
                    )

        bench = self.cfg.benchmark
        if bench.search_method == "bayesian" and bench.bayesian_config is not None:
            objective = bench.bayesian_config.objective_metric
            metrics = test.metadata.get("metrics") or {}
            if metrics.get(objective) is None:
                names = sorted(k for k, v in metrics.items() if v is not None)
                shown = ", ".join(names[:15]) + (
                    f", ... ({len(names)} in total)" if len(names) > 15 else "")
                problems.append(
                    f"bayesian_config.objective_metric '{objective}' is not in the "
                    f"test's results (metrics: {shown or 'none'}). The optimizer "
                    "would learn nothing: fix the metric name."
                )
        return problems

    def _start_hooks(self) -> None:
        """
        Fire start hooks once, after the planner yielded its first test.

        Planners build their matrix lazily on the first request, so this is
        the earliest point where the total number of tests is known.
        """
        if self.hooks is not None and not self.hooks.started:
            self.hooks.start(total=self.planner.get_progress().get('total', 0))

    def _run_outcome(self, crashed: bool) -> str:
        """Why the run ended, as reported to finish hooks."""
        if crashed:
            return "crashed"
        if self.interrupted:
            return "interrupted"
        if self.stop_reason in ("fail_fast", "missing_results"):
            return self.stop_reason
        if self.budget_exceeded:
            return "budget_exceeded"
        return "completed"

    def _record_hook_status(self, status: str) -> None:
        """Feed one concluded test to the hook manager (main thread only)."""
        if self.hooks is None:
            return
        self.hooks.record(
            status,
            total=self.planner.get_progress().get('total', 0),
            core_hours=self.accumulated_core_hours,
        )

    def _show_progress(self, test_count: int) -> None:
        """Display progress and budget information periodically."""
        progress = self.planner.get_progress()
        total = progress['total']

        # In parallel mode, planner's attempt_count includes in-flight tests.
        # Use actual completions (completed_tests + cache hits + skipped) for
        # an accurate display.
        if self.effective_parallel > 1:
            completed = len(self.completed_tests) + self.skipped_cache_only
        else:
            completed = progress['completed']

        remaining = max(0, total - completed)
        percentage = (completed / total * 100) if total > 0 else 0

        show_progress = (
            test_count % 10 == 0 or
            int(percentage) in [25, 50, 75] or
            remaining == 0
        )

        if show_progress and total > 0:
            progress_bar = self._make_progress_bar(percentage)
            self.logger.info("-" * 70)
            self.logger.info(f"Progress: {progress_bar} {percentage:.1f}%")
            self.logger.info(f"  Completed: {completed}/{total} tests ({remaining} remaining)")

            if self.max_core_hours is not None:
                used_pct = (self.accumulated_core_hours / self.max_core_hours * 100) if self.max_core_hours > 0 else 0
                remaining_budget = self.max_core_hours - self.accumulated_core_hours
                saved_str = f", {self.saved_core_hours:.2f} saved by cache" if self.saved_core_hours > 0 else ""
                self.logger.info(f"  Core-hours: {self.accumulated_core_hours:.2f}/{self.max_core_hours:.2f} ({used_pct:.1f}% used, {remaining_budget:.2f} remaining{saved_str})")
            else:
                saved_str = f", {self.saved_core_hours:.2f} saved by cache" if self.saved_core_hours > 0 else ""
                self.logger.info(f"  Core-hours: {self.accumulated_core_hours:.2f}{saved_str}")

            self.logger.info("-" * 70)

    def _budget_exceeded_check(self) -> bool:
        """Check if budget limit has been reached. Thread-safe."""
        if self.max_core_hours is None:
            return False
        with self._budget_lock:
            exceeded = self.accumulated_core_hours >= self.max_core_hours
        if exceeded:
            self.budget_exceeded = True
            self.logger.warning("=" * 70)
            self.logger.warning(f"Budget limit reached: {self.accumulated_core_hours:.2f} / {self.max_core_hours:.2f} core-hours")
            self.logger.warning("Stopping execution of further tests.")
            self.logger.warning("=" * 70)
        return exceeded

    # ------------------------------------------------------------------ #
    # Sequential execution (parallel=1, original behavior)
    # ------------------------------------------------------------------ #

    def _run_sequential(self, test_count: int) -> int:
        """Run tests one at a time (original behavior)."""
        while True:
            if self.interrupted:
                break

            if self._budget_exceeded_check():
                break

            test = self.planner.next_test()
            if test is None:
                break

            self._start_hooks()
            test_count += 1

            self.logger.debug(
                f"[Test {test_count:3d}] Starting: exec_id={test.execution_id} "
                f"rep={test.repetition}/{test.repetitions}"
            )

            used_cache = self._try_cache_read(test)

            if not used_cache:
                # Cache-only mode: skip uncached tests
                if self.cache_only:
                    self.skipped_cache_only += 1
                    test.metadata['__executor_status'] = 'SKIPPED'
                    test.metadata['__skip_reason'] = 'Not in cache (cache-only mode)'
                    self.logger.info(
                        f"[{test_count:3d}] {test.execution_id} (rep {test.repetition}/{test.repetitions}) "
                        f"-> SKIPPED (not in cache)"
                    )
                    probes = self.cfg.benchmark.probes
                    execution_index = probes.execution_index if probes else self.cfg.benchmark.track_executions
                    if execution_index:
                        self._write_status_file(test, status='SKIPPED')
                    self.planner.record_completed_test(test)
                    self._record_hook_status('SKIPPED')
                    continue

                # An interrupt may have landed between next_test() and here;
                # do not submit a new job if we are shutting down.
                if self.interrupted:
                    break

                self._execute_and_cache(test)

            should_stop = self._process_completed(test, test_count, used_cache)
            if should_stop:
                break

            self._show_progress(test_count)

        return test_count

    # ------------------------------------------------------------------ #
    # Parallel execution (parallel>1, batch-dispatch pattern)
    # ------------------------------------------------------------------ #

    def _run_parallel(self, test_count: int) -> int:
        """Run tests with concurrent execution using a thread pool."""
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.effective_parallel
        )
        self._thread_pool = pool

        # Map future -> (test, test_number, used_cache)
        in_flight: Dict[concurrent.futures.Future, tuple] = {}

        # Drain-phase flag: set once when the planner is exhausted but
        # in-flight tests remain. Used to log a clear "waiting" message.
        drain_logged = False

        try:
            while True:
                if self.interrupted:
                    break

                if self._budget_exceeded_check():
                    break

                # Fill available slots
                available = self.effective_parallel - len(in_flight)
                batch = []
                if available > 0 and not self.interrupted:
                    batch = self.planner.next_tests(available)
                    if batch:
                        self._start_hooks()
                    for test in batch:
                        test_count += 1

                        self.logger.debug(
                            f"[Test {test_count:3d}] Starting: exec_id={test.execution_id} "
                            f"rep={test.repetition}/{test.repetitions}"
                        )

                        # Cache check in main thread (fast, avoids thread overhead)
                        used_cache = self._try_cache_read(test)

                        if used_cache:
                            should_stop = self._process_completed(test, test_count, used_cache=True)
                            if should_stop:
                                self._cancel_in_flight(in_flight)
                                return test_count
                            self._show_progress(test_count)
                            continue

                        # Cache-only mode: skip uncached tests
                        if self.cache_only:
                            self.skipped_cache_only += 1
                            test.metadata['__executor_status'] = 'SKIPPED'
                            test.metadata['__skip_reason'] = 'Not in cache (cache-only mode)'
                            self.logger.info(
                                f"[{test_count:3d}] {test.execution_id} (rep {test.repetition}/{test.repetitions}) "
                                f"-> SKIPPED (not in cache)"
                            )
                            probes = self.cfg.benchmark.probes
                            execution_index = probes.execution_index if probes else self.cfg.benchmark.track_executions
                            if execution_index:
                                self._write_status_file(test, status='SKIPPED')
                            self.planner.record_completed_test(test)
                            self._record_hook_status('SKIPPED')
                            continue

                        # An interrupt may have landed mid-batch; stop
                        # submitting new jobs once we are shutting down.
                        if self.interrupted:
                            break

                        # Submit to thread pool. The SIGINT handler shuts
                        # the pool down asynchronously, so submit can raise
                        # even right after the interrupted check above.
                        try:
                            future = pool.submit(self._execute_and_cache, test)
                        except RuntimeError:
                            break
                        in_flight[future] = (test, test_count)

                if not in_flight and not batch:
                    break  # planner exhausted and nothing running

                # If there are open slots and the planner likely has more tests,
                # loop back to fill slots before blocking on wait
                if in_flight and len(in_flight) < self.effective_parallel and batch:
                    continue

                if not in_flight:
                    continue  # all were cache hits, loop to get more

                # Drain phase: planner is exhausted but some tests are still
                # running. Inform the user once so the runner doesn't appear hung.
                if not batch and in_flight and not drain_logged:
                    in_flight_ids = ", ".join(
                        str(in_flight[f][0].metadata.get("__jobid", "?"))
                        for f in in_flight
                    )
                    self.logger.info(
                        f"All tests scheduled. Waiting for {len(in_flight)} in-flight "
                        f"test(s) to finish (job ids: {in_flight_ids})..."
                    )
                    drain_logged = True

                # Wait for first completion
                done, _ = concurrent.futures.wait(
                    in_flight.keys(),
                    return_when=concurrent.futures.FIRST_COMPLETED
                )

                for future in done:
                    test, t_num = in_flight.pop(future)
                    try:
                        future.result()  # propagate exceptions
                    except Exception as exc:
                        self.logger.error(f"Test {test.execution_id} raised exception: {exc}")
                        test.metadata['__executor_status'] = 'ERROR'
                        test.metadata['__error'] = str(exc)

                    should_stop = self._process_completed(test, t_num, used_cache=False)
                    if should_stop:
                        self._cancel_in_flight(in_flight)
                        return test_count

                    self._show_progress(test_count)

        finally:
            pool.shutdown(wait=True)
            self._thread_pool = None

        return test_count

    def _cancel_in_flight(self, in_flight: dict) -> None:
        """Cancel all in-flight futures (used for fail-fast and budget exceeded)."""
        for future in in_flight:
            future.cancel()
        # Wait for non-cancelled futures to complete
        for future, (test, t_num) in list(in_flight.items()):
            if not future.cancelled():
                try:
                    future.result(timeout=5)
                except Exception:
                    pass

    def run(self):
        # Record benchmark start time (class attribute for signal handler access)
        self.benchmark_start_time = datetime.now()

        self.logger.info("=" * 70)
        self.logger.info(f"Starting IOPS Runner: {self.cfg.benchmark.name}")
        self.logger.info(f"Benchmark start time: {self.benchmark_start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        self.logger.info("=" * 70)

        # Write initial metadata file with static config-derived fields so that
        # a usable file exists even if the process is forcefully killed.
        self._init_run_metadata()

        # Start maintaining the status roll-up so watch/find can read one file
        # instead of scanning every execution folder. Mirrors the index root.
        probes = self.cfg.benchmark.probes
        execution_index = probes.execution_index if probes else self.cfg.benchmark.track_executions
        if execution_index and self.status_rollup is None:
            self.status_rollup = StatusRollup(
                run_root=Path(self.cfg.benchmark.workdir),
                benchmark_name=self.cfg.benchmark.name,
                repetitions=max(1, int(getattr(self.cfg.benchmark, "repetitions", 1) or 1)),
            )

        test_count = 0
        adaptive_results = None
        benchmark_end_time = None
        generate_report = False
        report_path = None
        crashed = False

        try:
            if self.effective_parallel > 1:
                test_count = self._run_parallel(test_count)
            else:
                test_count = self._run_sequential(test_count)

            # Final statistics
            self.logger.info("=" * 70)

            if self.budget_exceeded:
                self.logger.info(f"Benchmark stopped: {test_count} tests completed (budget limit reached)")
            elif self.stop_reason == "missing_results":
                self.logger.info(
                    f"Benchmark stopped: {test_count} tests started "
                    "(the first test that ran lacked expected results, see above)"
                )
            elif self.cache_only and self.skipped_cache_only > 0:
                self.logger.info(f"Benchmark completed (cache-only mode): {test_count} tests processed")
                self.logger.info(f"  From cache: {self.cache_hits}")
                self.logger.info(f"  Skipped (not in cache): {self.skipped_cache_only}")
            else:
                self.logger.info(f"Benchmark completed: {test_count} tests total")

            # Core-hours statistics (always show if any core-hours tracked)
            if self.accumulated_core_hours > 0 or self.saved_core_hours > 0:
                if self.max_core_hours is not None:
                    utilization = (self.accumulated_core_hours / self.max_core_hours * 100) if self.max_core_hours > 0 else 0
                    status_msg = "EXCEEDED" if self.budget_exceeded else "OK"
                    self.logger.info(
                        f"Budget: {self.accumulated_core_hours:.2f} / {self.max_core_hours:.2f} core-hours "
                        f"({utilization:.1f}% utilized) [{status_msg}]"
                    )
                else:
                    self.logger.info(f"Core-hours: {self.accumulated_core_hours:.2f}")
                if self.saved_core_hours > 0:
                    self.logger.info(f"Cache savings: {self.saved_core_hours:.2f} core-hours saved by cache hits")

            if self.cache and self.use_cache_reads:
                hit_rate = (self.cache_hits / test_count * 100) if test_count > 0 else 0
                cache_stats = f"Cache statistics: {self.cache_hits} hits, {self.cache_misses} misses ({hit_rate:.1f}% hit rate)"
                if self.skipped_cache_only > 0:
                    cache_stats += f", {self.skipped_cache_only} skipped (cache-only mode)"
                self.logger.info(cache_stats)
            elif self.cache:
                self.logger.info(f"Cache: {test_count} results written to database")

            # Render output path if it's a template
            output_path_display = self.actual_output_path
            if output_path_display is None:
                # Fallback: render the template manually
                try:
                    template = Template(str(self.cfg.output.sink.path))
                    output_path_display = template.render(workdir=str(self.cfg.benchmark.workdir))
                except Exception:
                    output_path_display = self.cfg.output.sink.path

            self.logger.info(f"Results saved to: {output_path_display}")
            self.logger.info("=" * 70)

            # Record benchmark end time and calculate timing metrics
            benchmark_end_time = datetime.now()
            total_runtime = (benchmark_end_time - self.benchmark_start_time).total_seconds()

            # Format runtime for display
            if total_runtime < 60:
                runtime_str = f"{total_runtime:.1f}s"
            elif total_runtime < 3600:
                runtime_str = f"{total_runtime/60:.1f}m ({total_runtime:.1f}s)"
            else:
                runtime_str = f"{total_runtime/3600:.2f}h ({total_runtime/60:.1f}m)"

            # Log timing summary
            self.logger.info("=" * 70)
            self.logger.info("BENCHMARK TIMING SUMMARY")
            self.logger.info("=" * 70)
            self.logger.info(f"Start time:    {self.benchmark_start_time.strftime('%Y-%m-%d %H:%M:%S')}")
            self.logger.info(f"End time:      {benchmark_end_time.strftime('%Y-%m-%d %H:%M:%S')}")
            self.logger.info(f"Total runtime: {runtime_str}")
            self.logger.info("=" * 70)

            # Adaptive probing results summary
            if hasattr(self.planner, 'get_probe_results'):
                probe_results = self.planner.get_probe_results()
                adaptive_var_name = self.planner._adaptive_var_name

                escalate_var_name = getattr(self.planner, '_escalate_var_name', None)

                self.logger.info("")
                if escalate_var_name:
                    self.logger.info(
                        f"Adaptive probing results for '{adaptive_var_name}' "
                        f"(escalating '{escalate_var_name}'):"
                    )
                else:
                    self.logger.info(f"Adaptive probing results for '{adaptive_var_name}':")

                for label, result in probe_results.items():
                    prefix = f"  {label}: " if label else "  "
                    if result.frontier:
                        # Staircase search: the frontier is the result, so show
                        # each rung rather than a single pair.
                        self.logger.info(f"{prefix.rstrip(': ')}:" if label else "  frontier:")
                        for point in result.frontier:
                            reached = (
                                point.last_value_before_stop
                                if point.last_value_before_stop is not None
                                else "nothing"
                            )
                            self.logger.info(
                                f"    {escalate_var_name}={point.escalate_value}: "
                                f"reached {adaptive_var_name}={reached}"
                            )
                        self.logger.info(
                            f"    stop_reason={result.stop_reason}, "
                            f"stopped at {adaptive_var_name}={result.stop_value}"
                        )
                    else:
                        parts = []
                        if result.stop_value is not None:
                            parts.append(f"stop_value={result.stop_value}")
                        parts.append(
                            f"last_value_before_stop={result.last_value_before_stop}"
                        )
                        parts.append(f"iterations={result.iterations}")
                        parts.append(f"stop_reason={result.stop_reason}")
                        self.logger.info(f"{prefix}{', '.join(parts)}")
                self.logger.info("")

                # Serialize for metadata JSON. found_value/failed_value are
                # deprecated aliases kept for readers written against 3.5.8 and
                # earlier; remove after 3.7.0.
                adaptive_results = {
                    adaptive_var_name: {
                        label: {
                            "stop_value": r.stop_value,
                            "last_value_before_stop": r.last_value_before_stop,
                            "iterations": r.iterations,
                            "stop_reason": r.stop_reason,
                            "found_value": r.last_value_before_stop,
                            "failed_value": r.stop_value,
                            **({
                                "escalate_var": escalate_var_name,
                                "frontier": [
                                    {
                                        escalate_var_name: p.escalate_value,
                                        "last_value_before_stop": p.last_value_before_stop,
                                    }
                                    for p in r.frontier
                                ],
                            } if r.frontier else {}),
                        }
                        for label, r in probe_results.items()
                    }
                }

            # The report is generated at the end of the finally block, once the
            # metadata update and resource trace summary it reads are written.
            generate_report = bool(self.cfg.reporting and self.cfg.reporting.enabled)

            # Cleanup: Cancel any remaining SLURM allocations (e.g., single-allocation mode)
            self._cleanup_remaining_jobs()

        except KeyboardInterrupt:
            self.interrupted = True
            self.logger.info("\n\nExecution interrupted by user (Ctrl+C)")

        except Exception:
            crashed = True
            raise

        finally:
            if benchmark_end_time is None:
                benchmark_end_time = datetime.now()

            # Update metadata with dynamic execution results
            self._update_run_metadata(
                test_count=test_count,
                benchmark_end_time=benchmark_end_time,
                planner_stats=self._get_planner_stats(),
                adaptive_results=adaptive_results,
            )

            # Aggregate resource traces if any tests completed
            self._aggregate_resource_traces(self.completed_tests)

            # Save report config template for easy regeneration
            save_report_config_template(self.cfg, logger=self.logger)

            # Flush the final status roll-up and mark it complete so offline
            # consumers (iops find) can trust it without scanning folders. On an
            # abrupt kill this never runs, complete stays false, and consumers
            # fall back to the folder scan.
            if self.status_rollup is not None:
                self.status_rollup.close(complete=True)
                self.status_rollup = None

            # Auto-generate report last: it reads the run metadata (timing,
            # system environment) and __iops_resource_summary.csv written above.
            if generate_report:
                report_path = self._generate_report()

            # Finish hooks go last so they can point to the report. finish()
            # waits for pending hooks, so a notification is not lost when
            # the process exits right after.
            if self.hooks is not None:
                self.hooks.finish(
                    outcome=self._run_outcome(crashed),
                    total=self.planner.get_progress().get('total', 0),
                    core_hours=self.accumulated_core_hours,
                    report_path=report_path,
                )
