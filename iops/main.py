import argparse
import logging
from pathlib import Path
from typing import Optional

from iops.logger import setup_logger
from iops.execution.runner import IOPSRunner
from iops.config.loader import load_generic_config, validate_generic_config, check_system_probe_compatibility, check_resource_sampler_compatibility
from iops.config.models import ConfigValidationError, GenericBenchmarkConfig
from iops.execution.matrix import build_execution_matrix
from iops.results.find import find_executions


def load_version():
    """
    Load the version of the IOPS Tool from the version file.
    """
    version_file = Path(__file__).parent / "VERSION"
    if not version_file.exists():
        raise FileNotFoundError(f"Version file not found: {version_file}")
    
    with version_file.open() as f:
        return f.read().strip()
    
def _literal_block_dumper():
    """Return a YAML Dumper that renders multi-line strings as literal blocks (|)."""
    import yaml

    class _Dumper(yaml.SafeDumper):
        pass

    def _str_representer(dumper, data):
        if '\n' in data:
            return dumper.represent_scalar('tag:yaml.org,2002:str', data, style='|')
        return dumper.represent_scalar('tag:yaml.org,2002:str', data)

    _Dumper.add_representer(str, _str_representer)
    return _Dumper


def _add_common_args(parser):
    """Add common arguments shared across subcommands."""
    parser.add_argument('--log-file', type=Path, default=Path("iops.log"), metavar='PATH',
                        help="Path to log file (default: iops.log)")
    parser.add_argument('--log-level', type=str, default='INFO',
                        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
                        help="Logging level (default: INFO)")
    parser.add_argument('--no-log-terminal', action='store_true',
                        help="Disable logging to terminal")
    parser.add_argument('-v', '--verbose', action='store_true',
                        help="Show full traceback for errors")


def _preprocess_args():
    """
    Preprocess command-line arguments to support shorthand syntax.

    If the first argument is a YAML file (ends with .yaml or .yml),
    automatically insert 'run' command. This allows:
        iops config.yaml  ->  iops run config.yaml
    """
    import sys

    if len(sys.argv) < 2:
        return

    first_arg = sys.argv[1]

    # Skip if it's already a known command, a flag, or --version/--help
    known_commands = {'run', 'check', 'find', 'report', 'generate', 'archive', 'cache', 'convert', 'studio', 'hooks', 'where'}
    if first_arg in known_commands or first_arg.startswith('-'):
        return

    # If first arg looks like a YAML file, insert 'run' command
    if first_arg.endswith('.yaml') or first_arg.endswith('.yml'):
        sys.argv.insert(1, 'run')


def _validate_args(args: argparse.Namespace, parser: argparse.ArgumentParser):
    """
    Validate command-line arguments for specific commands.
    Uses parser.error() for clean error messages.
    """
    if args.command == 'run':
        if args.max_core_hours is not None and args.max_core_hours <= 0:
            parser.error("--max-core-hours must be positive")

        if args.time_estimate is not None:
            for part in args.time_estimate.split(','):
                part = part.strip()
                try:
                    val = float(part)
                    if val <= 0:
                        raise ValueError
                except ValueError:
                    parser.error(f"Invalid --time-estimate value: '{part}' (expected positive number)")

        # --cache-only implies --use-cache
        if getattr(args, 'cache_only', False):
            args.use_cache = True

    if args.command == 'find':
        if args.interval < 1:
            parser.error("--interval must be at least 1 second")

def parse_arguments():
    _preprocess_args()

    parser = argparse.ArgumentParser(
        description="IOPS - A generic benchmark orchestration framework for automated parametric experiments.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  iops config.yaml                  Execute benchmark (shorthand)
  iops run config.yaml              Execute benchmark
  iops run config.yaml --dry-run    Preview execution plan
  iops check config.yaml            Validate configuration
  iops find ./workdir               List all executions
  iops find ./workdir nodes=4       Filter by parameter
  iops report ./run_001             Generate HTML report
  iops generate                     Create config template
  iops studio                       Launch the local web UI
  iops deps                         Show optional dependency status
  iops where                        Show where your runs are executing
  iops hooks test config.yaml       Fire the configured hooks once
"""
    )
    parser.add_argument('--version', action='version', version=f'IOPS Tool v{load_version()}')

    subparsers = parser.add_subparsers(dest='command', title='commands', metavar='<command>')

    # ---- run command ----
    run_parser = subparsers.add_parser('run', help='Execute a benchmark configuration',
                                        description='Execute a benchmark from a YAML configuration file.')
    run_parser.add_argument('config_file', type=Path, help="Path to the YAML configuration file")
    run_parser.add_argument('-n', '--dry-run', action='store_true',
                            help="Preview execution plan without running tests")
    run_parser.add_argument('--use-cache', action='store_true',
                            help="Reuse cached results, skip already executed tests")
    run_parser.add_argument('--max-core-hours', type=float, default=None, metavar='N',
                            help="Maximum CPU core-hours budget for execution")
    run_parser.add_argument('--time-estimate', type=str, default=None, metavar='SEC',
                            help="Estimated time per test (e.g., '120' or '60,120,300')")
    run_parser.add_argument('--cache-only', action='store_true',
                            help="Only use cached results; skip tests not in cache (requires cache_file)")
    run_parser.add_argument('--cache-strict', action='store_true',
                            help="Ignore cached results recorded without a command fingerprint "
                                 "(entries created by older IOPS versions or from a CSV file)")
    run_parser.add_argument('--fail-fast', action='store_true',
                            help="Stop execution on first test failure")
    run_parser.add_argument('--parallel', type=int, default=None, metavar='N',
                            help="Max concurrent test executions (overrides config)")
    run_parser.add_argument('--machine', type=str, default=None, metavar='NAME',
                            help="Apply machine-specific config overrides (or set IOPS_MACHINE env var)")
    run_parser.add_argument('--no-hooks', action='store_true',
                            help="Do not fire the hooks configured in the YAML file")
    run_parser.add_argument('--meline', action='store_true',
                            help=argparse.SUPPRESS)  # Easter egg: hide banner
    _add_common_args(run_parser)

    # ---- find command ----
    find_parser = subparsers.add_parser('find', help='Find and explore execution folders',
                                         description='Find execution folders in a workdir and display their parameters.')
    find_parser.add_argument('path', type=Path, help="Path to workdir or execution folder")
    find_parser.add_argument('filter', type=str, nargs='*', metavar='VAR=VALUE',
                             help="Filter executions by variable values (e.g., nodes=4 ppn=8)")
    find_parser.add_argument('--show-command', action='store_true',
                             help="Show the command column")
    find_parser.add_argument('--full', action='store_true',
                             help="Show full parameter values (no truncation)")
    find_parser.add_argument('--hide', type=str, default=None, metavar='COL1,COL2',
                             help="Hide specific columns (comma-separated, e.g., --hide path,command)")
    find_parser.add_argument('--status', type=str, default=None, metavar='STATUS',
                             help="Filter by execution status (SUCCEEDED, FAILED, ERROR, UNKNOWN, PENDING)")
    find_parser.add_argument('--cached', type=str, default=None, choices=['yes', 'no'],
                             help="Filter by cache status (yes=only cached, no=only executed)")
    find_parser.add_argument('--watch', '-w', action='store_true',
                             help="Continuously monitor execution status (requires: pip install 'iops-benchmark[watch]')")
    find_parser.add_argument('--interval', type=int, default=5, metavar='SECONDS',
                             help="Refresh interval in seconds for watch mode (default: 5, minimum: 1)")
    find_parser.add_argument('--metrics', '-m', action='store_true',
                             help="Show metric columns with average values (watch mode only)")
    find_parser.add_argument('--filter-metric', type=str, action='append', metavar='METRIC<OP>VALUE',
                             help="Filter by metric value, e.g., 'bwMiB>1000' (watch mode only, can repeat)")
    _add_common_args(find_parser)

    # ---- report command ----
    report_parser = subparsers.add_parser('report', help='Generate HTML report from completed run',
                                           description='Generate an interactive HTML report from benchmark results.')
    report_parser.add_argument('path', type=Path, help="Path to the run directory (e.g., ./workdir/run_001)")
    report_parser.add_argument('--report-config', type=Path, default=None, metavar='PATH',
                               help="Custom report config YAML (auto-detects report_config.yaml in workdir)")
    report_parser.add_argument('-o', '--output', type=Path, default=None, metavar='PATH',
                               help="Explicit output path for the HTML report "
                                    "(overrides output_dir/output_filename from the config)")
    report_parser.add_argument('--export-plots', action='store_true',
                               help="Export plots as image files to __iops_plots folder")
    report_parser.add_argument('--plot-format', type=str, default='pdf',
                               choices=['pdf', 'png', 'svg', 'jpg', 'webp'],
                               help="Image format for exported plots (default: pdf)")
    _add_common_args(report_parser)

    # ---- generate command ----
    generate_parser = subparsers.add_parser('generate', help='Generate a default config template',
                                             description='Generate a YAML configuration template to get started.')
    generate_parser.add_argument('output', type=Path, nargs='?', default=Path("iops_config.yaml"),
                                 help="Output file path (default: iops_config.yaml)")

    # Executor type (mutually exclusive)
    executor_group = generate_parser.add_mutually_exclusive_group()
    executor_group.add_argument('--local', action='store_true', dest='executor_local',
                                help="Generate template for local execution")
    executor_group.add_argument('--slurm', action='store_true', dest='executor_slurm',
                                help="Generate template for SLURM cluster execution (default)")

    # Benchmark type (mutually exclusive)
    benchmark_group = generate_parser.add_mutually_exclusive_group()
    benchmark_group.add_argument('--ior', action='store_true', dest='benchmark_ior',
                                 help="Generate IOR benchmark template (default)")
    benchmark_group.add_argument('--mdtest', action='store_true', dest='benchmark_mdtest',
                                 help="Generate mdtest metadata benchmark template")

    benchmark_group.add_argument('--io500', action='store_true', dest='benchmark_io500',
                                 help="Generate io500 benchmark template")

    # Template complexity
    generate_parser.add_argument('--full', action='store_true',
                                 help="Generate fully documented template with all options")

    # Machine overrides
    generate_parser.add_argument('--machines', action='store_true',
                                 help="Include a 'machines' section with cross-executor overrides (local <-> SLURM)")

    # Examples
    generate_parser.add_argument('--examples', action='store_true',
                                 help="Copy example configurations and scripts to ./examples/")

    _add_common_args(generate_parser)

    # ---- check command ----
    check_parser = subparsers.add_parser('check', help='Validate a configuration file',
                                          description='Validate a YAML configuration file without executing.')
    check_parser.add_argument('config_file', type=Path, help="Path to the YAML configuration file")
    check_parser.add_argument('--machine', type=str, default=None, metavar='NAME',
                              help="Apply machine-specific config overrides (or set IOPS_MACHINE env var)")
    check_parser.add_argument('--resolve', nargs='?', const='-', default=None, metavar='FILE',
                              help="Output resolved config as YAML (to stdout or FILE)")
    _add_common_args(check_parser)

    # ---- archive command with subcommands ----
    archive_parser = subparsers.add_parser('archive', help='Archive and extract IOPS workdirs',
                                            description='Create and extract IOPS archives for portability.')
    archive_subparsers = archive_parser.add_subparsers(dest='archive_command', title='archive commands',
                                                        metavar='<archive-command>')

    # archive create
    archive_create_parser = archive_subparsers.add_parser('create', help='Create archive from workdir or run',
                                                           description='Create a compressed archive from an IOPS run or workdir.')
    archive_create_parser.add_argument('source', type=Path, help='Path to workdir or run directory')
    archive_create_parser.add_argument('filter', type=str, nargs='*', metavar='VAR=VALUE',
                                       help='Filter by variable values (e.g., nodes=4)')
    archive_create_parser.add_argument('-o', '--output', type=Path, default=None, metavar='PATH',
                                       help='Output archive path (default: <source>.tar.gz)')
    archive_create_parser.add_argument('--compression', choices=['gz', 'bz2', 'xz', 'none'],
                                       default='gz', help='Compression format (default: gz)')
    archive_create_parser.add_argument('--no-progress', action='store_true',
                                       help='Disable progress bar')
    archive_create_parser.add_argument('--partial', action='store_true',
                                       help='Create partial archive with only filtered executions')
    archive_create_parser.add_argument('--status', type=str, default=None, metavar='STATUS',
                                       help='Filter by execution status (SUCCEEDED, FAILED, etc.)')
    archive_create_parser.add_argument('--cached', type=str, choices=['yes', 'no'], default=None,
                                       help='Filter by cache status')
    archive_create_parser.add_argument('--min-reps', type=int, default=None, metavar='N',
                                       help='Include executions with at least N completed repetitions')
    _add_common_args(archive_create_parser)

    # archive extract
    archive_extract_parser = archive_subparsers.add_parser('extract', help='Extract archive to directory',
                                                            description='Extract an IOPS archive to a directory.')
    archive_extract_parser.add_argument('archive', type=Path, help='Path to archive file')
    archive_extract_parser.add_argument('-o', '--output', type=Path, default=None, metavar='PATH',
                                        help='Output directory (default: a folder named after the archive)')
    archive_extract_parser.add_argument('--no-verify', action='store_true',
                                        help='Skip integrity verification')
    archive_extract_parser.add_argument('--no-progress', action='store_true',
                                        help='Disable progress bar')
    _add_common_args(archive_extract_parser)

    # ---- cache command with subcommands ----
    cache_parser = subparsers.add_parser('cache', help='Cache management commands',
                                          description='Manage IOPS execution cache.')
    cache_subparsers = cache_parser.add_subparsers(dest='cache_command', title='cache commands',
                                                    metavar='<cache-command>')

    # cache create
    cache_create_parser = cache_subparsers.add_parser('create', help='Create a cache from a CSV file',
                                                      description='Build an IOPS execution cache from a CSV file, '
                                                                  'mapping columns to parameters and metrics.')
    cache_create_parser.add_argument('csv_file', type=Path, help='Path to the input CSV file')
    cache_create_parser.add_argument('-o', '--output', type=Path, default=None, metavar='PATH',
                                     help='Output cache database path (default: <csv_stem>_cache.db)')
    cache_create_parser.add_argument('--params', type=str, required=True, metavar='COL1,COL2',
                                     help='Comma-separated CSV columns to treat as parameters (the cache key)')
    cache_create_parser.add_argument('--metrics', type=str, required=True, metavar='COL1,COL2',
                                     help='Comma-separated CSV columns to treat as metrics')
    cache_create_parser.add_argument('--repetition-column', type=str, default=None, metavar='COL',
                                     help='CSV column holding the repetition number '
                                          '(default: auto-number per unique parameter set)')
    cache_create_parser.add_argument('--delimiter', type=str, default=',', metavar='CHAR',
                                     help="CSV field delimiter (default: ',')")
    cache_create_parser.add_argument('--no-progress', action='store_true',
                                     help='Disable progress bar')
    _add_common_args(cache_create_parser)

    # cache rebuild
    cache_rebuild_parser = cache_subparsers.add_parser('rebuild', help='Rebuild cache with modified variables',
                                                        description='Rebuild a cache database with excluded or added variables.')
    cache_rebuild_parser.add_argument('source', type=Path, help='Path to source cache database')
    cache_rebuild_parser.add_argument('--exclude', type=str, default=None, metavar='VAR1,VAR2',
                                      help='Comma-separated list of variables to exclude from hash')
    cache_rebuild_parser.add_argument('--add', type=str, action='append', default=None, metavar='VAR[:TYPE]=VALUE',
                                      help='Add a variable to all entries. TYPE is int/float/str/bool (default: str). Can be repeated.')
    cache_rebuild_parser.add_argument('-o', '--output', type=Path, default=None, metavar='PATH',
                                      help='Output database path (default: <source>_rebuilt.db)')
    _add_common_args(cache_rebuild_parser)

    # cache list
    cache_list_parser = cache_subparsers.add_parser('list', help='List cached entries',
                                                     description='List cached entries, one row per parameter set and command.')
    cache_list_parser.add_argument('source', type=Path, help='Path to cache database')
    cache_list_parser.add_argument('filter', type=str, nargs='*', metavar='VAR=VALUE',
                                    help='Filter entries by variable values (e.g., nodes=4 ppn=8)')
    cache_list_parser.add_argument('--full', action='store_true',
                                    help='Show full parameter/metric values without truncation')
    cache_list_parser.add_argument('--no-metrics', action='store_true',
                                    help='Hide metric columns')
    cache_list_parser.add_argument('--limit', type=int, default=None, metavar='N',
                                    help='Limit output to N most recently cached entries')
    cache_list_parser.add_argument('--json', action='store_true',
                                    help='Emit entries as JSON (one array) for scripting')
    _add_common_args(cache_list_parser)

    # cache show
    cache_show_parser = cache_subparsers.add_parser('show', help='Show full details of a cached entry',
                                                     description='Show parameters, metrics, and metadata for one cached entry.')
    cache_show_parser.add_argument('source', type=Path, help='Path to cache database')
    cache_show_parser.add_argument('hash', type=str, help='Full hash or git-style prefix')
    cache_show_parser.add_argument('--full', action='store_true',
                                    help='Show full values without truncation')
    cache_show_parser.add_argument('--json', action='store_true',
                                    help='Emit the entry as JSON for scripting')
    _add_common_args(cache_show_parser)

    # cache stats
    cache_stats_parser = cache_subparsers.add_parser('stats', help='Show cache summary statistics',
                                                      description='Print counts and date range for a cache database.')
    cache_stats_parser.add_argument('source', type=Path, help='Path to cache database')
    cache_stats_parser.add_argument('--json', action='store_true',
                                     help='Emit stats as JSON for scripting')
    _add_common_args(cache_stats_parser)

    # ---- convert command ----
    convert_parser = subparsers.add_parser('convert', help='Convert JUBE XML to IOPS YAML',
                                            description='Convert a JUBE benchmark XML file to IOPS YAML format.')
    convert_parser.add_argument('input_file', type=Path, help="Path to the JUBE XML file")
    convert_parser.add_argument('-o', '--output', type=Path, default=None, metavar='PATH',
                                help="Output YAML path (default: <input_stem>_iops.yaml)")
    convert_parser.add_argument('--benchmark', type=str, default=None, metavar='NAME',
                                help="Select a specific benchmark if XML contains multiple")
    convert_parser.add_argument('--executor', type=str, default='local', choices=['local', 'slurm'],
                                help="Target executor (default: local)")
    convert_parser.add_argument('-n', '--dry-run', action='store_true',
                                help="Print converted YAML to stdout instead of writing a file")
    _add_common_args(convert_parser)

    # ---- studio command ----
    studio_parser = subparsers.add_parser('studio', help='Launch the IOPS Studio web UI',
                                           description='Start the local IOPS Studio web client.')
    studio_parser.add_argument('--host', type=str, default='127.0.0.1', metavar='ADDR',
                               help="Host/address to bind the server to (default: 127.0.0.1)")
    studio_parser.add_argument('--port', type=int, default=8080, metavar='PORT',
                               help="Port to serve on (default: 8080)")
    studio_parser.add_argument('--no-browser', action='store_true',
                               help="Do not open a browser window automatically")
    _add_common_args(studio_parser)

    # ---- hooks command with subcommands ----
    hooks_parser = subparsers.add_parser('hooks', help='Inspect and test run hooks',
                                         description='Inspect and test the hooks defined in a configuration file.')
    hooks_subparsers = hooks_parser.add_subparsers(dest='hooks_command', title='hooks commands',
                                                   metavar='<hooks-command>')

    # hooks test
    hooks_test_parser = hooks_subparsers.add_parser(
        'test', help='Fire hooks once with sample values',
        description='Render each hook command against a sample run context (a run of 100 '
                    'tests, matched to the hook threshold) and run it now, so a command can be checked before a long run. '
                    'Nothing is benchmarked and no run folder is created.')
    hooks_test_parser.add_argument('config_file', type=Path, help="Path to the YAML configuration file")
    hooks_test_parser.add_argument('--hook', type=str, action='append', default=None, metavar='NAME',
                                   help="Only fire this hook (repeatable)")
    hooks_test_parser.add_argument('--event', type=str, default=None, metavar='EVENT',
                                   help="Only fire hooks for this event")
    hooks_test_parser.add_argument('--render-only', action='store_true',
                                   help="Print the rendered commands without running them")
    hooks_test_parser.add_argument('--machine', type=str, default=None, metavar='NAME',
                                   help="Apply machine-specific config overrides (or set IOPS_MACHINE env var)")
    _add_common_args(hooks_test_parser)

    # ---- deps command ----
    deps_parser = subparsers.add_parser('deps', help='Show optional dependency status',
                                        description='List the optional dependencies of IOPS, '
                                                    'what each one enables, and whether it is installed.')
    deps_parser.add_argument('--missing', action='store_true',
                             help="List only the dependencies that are not installed")
    deps_parser.add_argument('--check', action='store_true',
                             help="Exit with status 1 if any listed dependency is missing (for CI)")
    _add_common_args(deps_parser)

    # ---- where command ----
    where_parser = subparsers.add_parser(
        'where', help='Show where your IOPS runs are executing',
        description='List the runs recorded in the per-user run registry: their run '
                    'folder, the host they run on, progress, and how to reattach. '
                    'Records live in $IOPS_STATE_DIR/runs (default '
                    '~/.local/state/iops/runs). Set IOPS_NO_RUN_REGISTRY=1 to stop '
                    'iops run from recording runs.')
    where_parser.add_argument('name', nargs='?', default=None,
                              help="Only show runs whose benchmark name or run folder contains this text")
    where_parser.add_argument('-a', '--all', action='store_true',
                              help="Also show ended and lost runs (default: only running or stale ones)")
    where_parser.add_argument('-q', '--path', action='store_true',
                              help="Print only the run folder of the most recent match "
                                   "(e.g. cd \"$(iops where -q)\")")
    where_parser.add_argument('--json', action='store_true',
                              help="Print the matching records as JSON")
    where_parser.add_argument('--prune', action='store_true',
                              help="Delete ended and lost records older than the retention period")

    args = parser.parse_args()

    # Show help if no command provided
    if args.command is None:
        parser.print_help()
        parser.exit()
    
    # validate args for specific commands
    _validate_args(args, parser)

    return args


def initialize_logger(args):
    # Bare parent commands (e.g. 'iops archive' with no subcommand) do not
    # carry the common logging arguments, so fall back to defaults instead of
    # crashing before the friendly "no subcommand" message can be shown.
    log_file = getattr(args, 'log_file', Path("iops.log"))
    log_level = getattr(args, 'log_level', 'INFO')
    no_log_terminal = getattr(args, 'no_log_terminal', False)
    return setup_logger(
        name="iops",
        log_file=log_file,
        to_stdout=not no_log_terminal,
        to_file=log_file is not None,
        level=getattr(logging, log_level.upper(), logging.INFO)
    )


def log_execution_context(cfg: GenericBenchmarkConfig, args: argparse.Namespace, logger: logging.Logger):
    """
    Log the execution context in a human-readable way.
    Called once at startup.
    """

    sep = "=" * 80
    sub = "-" * 60

    IOPS_VERSION = load_version()  # ideally import from iops.__version__

    banner = r"""
        ██╗ ██████╗ ██████╗ ███████╗
        ██║██╔═══██╗██╔══██╗██╔════╝
        ██║██║   ██║██████╔╝███████╗
        ██║██║   ██║██╔═══╝ ╚════██║
        ██║╚██████╔╝██║     ███████║
        ╚═╝ ╚═════╝ ╚═╝     ╚══════╝
        """

    sep = "=" * 80

    # Easter egg: --meline hides the banner
    if not getattr(args, 'meline', False):
        logger.info("")
        for line in banner.strip("\n").splitlines():
            logger.info(line)

        logger.info("")
        logger.info("  IOPS")
        logger.info(f"  Version: {IOPS_VERSION}")
        logger.info(f"  Config File: {args.config_file}")
        logger.info("")
        logger.info(sep)
    logger.debug("Execution Context")
    logger.debug(sep)

    # ------------------------------------------------------------------
    logger.debug("Command-line arguments:")
    logger.debug(f"  {args}")

    # ------------------------------------------------------------------
    logger.debug(sub)
    logger.debug("Benchmark")
    logger.debug(sub)
    logger.debug(f"  Name       : {cfg.benchmark.name}")
    if cfg.benchmark.description:
        logger.debug(f"  Description: {cfg.benchmark.description}")
    logger.debug(f"  Workdir    : {cfg.benchmark.workdir}")
    logger.debug(f"  Repetitions: {cfg.benchmark.repetitions}")
    logger.debug(f"  Executor   : {cfg.benchmark.executor}")
    if cfg.benchmark.cache_file:
        logger.debug(f"  Cache File : {cfg.benchmark.cache_file}")

    # Budget configuration
    if cfg.benchmark.max_core_hours or args.max_core_hours:
        budget = args.max_core_hours if args.max_core_hours else cfg.benchmark.max_core_hours
        logger.info(f"  Budget     : {budget} core-hours")
        if cfg.benchmark.cores_expr:
            logger.debug(f"  Cores expr : {cfg.benchmark.cores_expr}")
        else:
            logger.debug(f"  Cores expr : 1 (default)")


    # ------------------------------------------------------------------
    logger.debug(sub)
    logger.debug("Variables (vars)")
    logger.debug(sub)

    swept_vars = []
    derived_vars = []
    for name, var in cfg.vars.items():
        if var.sweep:
            swept_vars.append(name)
        elif var.expr:
            derived_vars.append(name)

    if swept_vars:
        logger.debug(f"  Swept: {', '.join(swept_vars)}")
    if derived_vars:
        logger.debug(f"  Derived: {', '.join(derived_vars)}")

    # ------------------------------------------------------------------
    # Exhaustive vars (if specified)
    if cfg.benchmark.exhaustive_vars:
        logger.debug(sub)
        logger.debug("Exhaustive Variables")
        logger.debug(sub)
        logger.debug("  These variables will be fully tested for each search point:")
        for var_name in cfg.benchmark.exhaustive_vars:
            logger.debug(f"    - {var_name}")

    # ------------------------------------------------------------------
    logger.debug(sub)
    logger.debug("Command")
    logger.debug(sub)
    cmd_lines = cfg.command.template.strip().split('\n')
    logger.debug(f"  Template: {len(cmd_lines)} lines")
    if cfg.command.env:
        logger.debug(f"  Environment: {len(cfg.command.env)} variables")
    if cfg.command.labels:
        logger.debug(f"  Labels: {len(cfg.command.labels)} defined")

    # ------------------------------------------------------------------
    logger.debug(sub)
    logger.debug("Execution Scripts")
    logger.debug(sub)

    for i, script in enumerate(cfg.scripts, start=1):
        script_lines = script.script_template.strip().split('\n')
        logger.debug(f"  Script #{i}: {script.name} ({len(script_lines)} lines)")

        if script.post:
            post_lines = script.post.script.strip().split('\n')
            logger.debug(f"    Post-script: {len(post_lines)} lines")

        if script.parser:
            logger.debug(f"    Parser: file={script.parser.file}")
            logger.debug(f"    Metrics: {[m.name for m in script.parser.metrics]}")

    # ------------------------------------------------------------------    
    logger.debug(sub)
    logger.debug("Output")
    logger.debug(sub)

    sink = cfg.output.sink
    logger.debug(f"  Type : {sink.type}")
    logger.debug(f"  Path : {sink.path}")

    if sink.type == "sqlite":
        logger.debug(f"  Table: {sink.table}")

    # Field selection policy
    if sink.exclude:
        logger.debug("  Selection: exclude (all fields will be saved except these)")
        logger.debug("  Exclude:")
        for field in sink.exclude:
            logger.debug(f"    - {field}")
    else:
        logger.debug("  Selection: default (all vars, metadata, metrics, and benchmark/execution fields will be saved)")




def _hooks_test(args, logger) -> Optional[int]:
    """Fire the selected hooks once against a sample context. Returns 1 if any failed."""
    from iops.execution.hooks import (describe_hook_trigger, hook_environment,
                                      render_hook_command, run_hook_command, sample_hook_context)

    try:
        cfg = load_generic_config(args.config_file, logger=logger, machine=args.machine,
                                  create_dirs=False)
    except ConfigValidationError as e:
        logger.error(f"Configuration error: {e}")
        return 1

    hooks = cfg.hooks
    if args.hook:
        unknown = sorted(set(args.hook) - {h.name for h in hooks})
        if unknown:
            logger.error(f"Unknown hook(s): {', '.join(unknown)}. "
                         f"Defined: {', '.join(h.name for h in hooks) or 'none'}")
            return 1
        hooks = [h for h in hooks if h.name in args.hook]
    if args.event:
        hooks = [h for h in hooks if h.event == args.event]
    if not hooks:
        logger.warning("No hooks to fire (none defined, or none match the filters)")
        return

    workdir = Path(cfg.benchmark.workdir)
    failures = 0
    for hook in hooks:
        ctx = sample_hook_context(hook, cfg.benchmark.name, workdir)
        rendered = render_hook_command(hook.command, ctx)
        print(f"== {hook.name}: {describe_hook_trigger(hook)}")
        print(f"   command: {rendered}")
        if args.render_only:
            continue
        result = run_hook_command(hook, rendered, hook_environment(ctx), cwd=workdir)
        if result.error:
            print(f"   error: {result.error}")
        elif result.timed_out:
            print(f"   timed out after {hook.timeout:g}s")
        else:
            print(f"   exit code {result.exit_code} ({result.duration:.2f}s)")
        for name, text in (("stdout", result.stdout), ("stderr", result.stderr)):
            if text.strip():
                print(f"   {name}:")
                for line in text.rstrip().splitlines():
                    print(f"     {line}")
        if not result.ok:
            failures += 1
    if failures:
        logger.error(f"{failures} of {len(hooks)} hook(s) failed")
        return 1


def _where(args) -> Optional[int]:
    """`iops where`: list runs from the per-user run registry."""
    import json
    from iops.execution import run_registry as reg

    if args.prune:
        removed = reg.prune()
        print(f"Removed {removed} record(s) from {reg.runs_dir()}")
        return

    reg.prune()
    entries = reg.list_runs()
    if args.name:
        needle = args.name.lower()
        entries = [e for e in entries
                   if needle in str(e['benchmark'] or '').lower()
                   or needle in str(e['run_dir'] or '').lower()]

    if args.path:
        # Prefer the newest active run, else the newest one at all.
        pick = next((e for e in entries if e.active), entries[0] if entries else None)
        if pick is None:
            return 1
        print(pick['run_dir'])
        return

    shown = entries if args.all else [e for e in entries if e.active]

    if args.json:
        print(json.dumps([reg.entry_to_json(e) for e in shown], indent=2))
        return

    if shown:
        print(reg.format_runs(shown))
        return

    if not entries:
        print(f"No runs recorded in {reg.runs_dir()}")
        return
    last = entries[0]
    print("No active runs. Most recent:\n")
    print(reg.format_runs([last]))
    print("\nUse --all to list every recorded run.")


def main():
    args = parse_arguments()

    # `iops where` only reads the run registry; skip the logger so it does not
    # create an iops.log in whatever folder it is called from.
    if args.command == 'where':
        return _where(args)

    logger = initialize_logger(args)

    # ---- deps command ----
    if args.command == 'deps':
        from iops.deps import format_status, install_hint, missing_extras

        print(f"Optional dependencies for IOPS {load_version()}\n")
        print(format_status(missing_only=args.missing))

        missing = missing_extras()
        if missing:
            print(f"\nInstall the missing ones with:\n  {install_hint(missing)}")
        if args.check and missing:
            return 1
        return

    # ---- hooks command ----
    if args.command == 'hooks':
        if args.hooks_command != 'test':
            logger.error("Usage: iops hooks test <config.yaml> [--hook NAME] [--event EVENT] [--render-only]")
            return 1
        return _hooks_test(args, logger)

    # ---- studio command ----
    if args.command == 'studio':
        try:
            from iops.studio.server import launch
            launch(host=args.host, port=args.port, open_browser=not args.no_browser)
        except ImportError as e:
            # Missing NiceGUI: show the friendly install hint, not a traceback.
            logger.error(str(e))
            if args.verbose:
                raise
        except KeyboardInterrupt:
            logger.info("\n\nIOPS Studio stopped")
        return

    # ---- generate command ----
    if args.command == 'generate':
        from iops.setup import BenchmarkWizard

        try:
            # Determine executor (default: slurm)
            executor = "local" if args.executor_local else "slurm"

            # Determine benchmark (default: ior)
            benchmark = "ior"
            if args.benchmark_io500:
                benchmark = "io500"
            elif args.benchmark_mdtest:
                benchmark = "mdtest"

            wizard = BenchmarkWizard()
            output_path = str(args.output) if args.output else None
            output_file = wizard.run(
                output_path=output_path,
                executor=executor,
                benchmark=benchmark,
                full_template=args.full,
                copy_examples=args.examples,
                include_machines=args.machines,
            )
            
        except KeyboardInterrupt:
            logger.info("\n\nTemplate generation cancelled by user")
        except Exception as e:
            logger.error(f"Template generation failed: {e}")
            if args.verbose:
                raise
        return

    # ---- find command ----
    if args.command == 'find':
        # Parse hide columns
        hide_columns = set()
        if args.hide:
            hide_columns = {col.strip() for col in args.hide.split(',')}

        # Parse cached filter (convert string to bool)
        cached_filter = None
        if args.cached:
            cached_filter = args.cached == 'yes'

        if args.watch:
            # Watch mode - requires rich library
            from iops.results.watch import watch_executions, WatchModeError
            try:
                watch_executions(
                    args.path,
                    args.filter,
                    show_command=args.show_command,
                    show_full=args.full,
                    hide_columns=hide_columns,
                    status_filter=args.status,
                    interval=args.interval,
                    cached_filter=cached_filter,
                    show_metrics=args.metrics,
                    metric_filters=getattr(args, 'filter_metric', None)
                )
            except WatchModeError as e:
                logger.error(str(e))
                return
        else:
            find_executions(
                args.path,
                args.filter,
                show_command=args.show_command,
                show_full=args.full,
                hide_columns=hide_columns,
                status_filter=args.status,
                cached_filter=cached_filter
            )
        return

    # ---- report command ----
    if args.command == 'report':
        from iops.reporting.report_generator import generate_report_from_workdir
        from iops.config.loader import load_report_config

        logger.info("=" * 70)
        logger.info("REPORT MODE: Generating HTML report")
        logger.info("=" * 70)
        logger.info(f"Reading results from: {args.path}")

        # Load report config: explicit flag > auto-detect in workdir > metadata defaults
        report_config = None
        config_path = args.report_config

        # Auto-detect report_config.yaml in workdir if not explicitly provided
        if config_path is None:
            default_config = args.path / "report_config.yaml"
            if default_config.exists():
                config_path = default_config
                logger.info(f"Auto-detected report config: {config_path}")

        if config_path:
            logger.info(f"Using report config: {config_path}")
            try:
                report_config = load_report_config(config_path)
            except Exception as e:
                logger.error(f"Failed to load report config: {e}")
                if args.verbose:
                    raise
                return

        try:
            report_path = generate_report_from_workdir(
                args.path,
                output_path=args.output,
                report_config=report_config,
                export_plots=args.export_plots,
                plot_format=args.plot_format
            )
            logger.info(f"✓ Report generated: {report_path}")
            logger.info("=" * 70)
        except Exception as e:
            logger.error(f"Failed to generate report: {e}")
            if args.verbose:
                raise
        return

    # ---- check command ----
    if args.command == 'check':
        machine = getattr(args, 'machine', None)

        if args.resolve is not None:
            import yaml as _yaml
            from iops.config.loader import resolve_yaml_config
            merged, errors = resolve_yaml_config(args.config_file, machine=machine)
            if errors:
                logger.error(f"Configuration validation failed with {len(errors)} error(s):")
                for i, err in enumerate(errors, 1):
                    logger.error(f"  {i}. {err}")
                return

            yaml_output = _yaml.dump(merged, default_flow_style=False, sort_keys=False,
                                     Dumper=_literal_block_dumper())
            if args.resolve == '-':
                print(yaml_output, end='')
            else:
                Path(args.resolve).write_text(yaml_output)
                logger.info(f"Resolved config written to: {args.resolve}")

            logger.info("Configuration is valid.")
            return
        else:
            from iops.config.loader import validate_yaml_config
            errors = validate_yaml_config(args.config_file, machine=machine)
            if errors:
                logger.error(f"Configuration validation failed with {len(errors)} error(s):")
                for i, err in enumerate(errors, 1):
                    logger.error(f"  {i}. {err}")
                return
            else:
                logger.info("Configuration is valid.")
                return

    # ---- archive command ----
    if args.command == 'archive':
        from iops.archive import create_archive, extract_archive
        from iops.archive.core import COMPRESSION_EXTENSIONS

        if args.archive_command == 'create':
            try:
                # Parse parameter filters from VAR=VALUE arguments
                param_filters = {}
                if hasattr(args, 'filter') and args.filter:
                    for f in args.filter:
                        if '=' in f:
                            key, value = f.split('=', 1)
                            param_filters[key] = value
                        else:
                            logger.warning(f"Ignoring invalid filter (expected VAR=VALUE): {f}")

                # Parse cached filter
                cached_filter = None
                if args.cached:
                    cached_filter = args.cached == 'yes'

                # --min-reps implies --partial
                min_reps = getattr(args, 'min_reps', None)
                is_partial = args.partial or min_reps is not None

                # Determine output path
                if args.output:
                    output_path = args.output
                else:
                    ext = COMPRESSION_EXTENSIONS.get(args.compression, ".tar.gz")
                    # Add -partial suffix for partial archives
                    suffix = "-partial" if is_partial else ""
                    output_path = Path(f"{args.source.name}{suffix}{ext}")

                archive_path = create_archive(
                    args.source,
                    output_path,
                    args.compression,
                    show_progress=not args.no_progress,
                    partial=is_partial,
                    status_filter=args.status,
                    cached_filter=cached_filter,
                    param_filters=param_filters if param_filters else None,
                    min_completed_reps=min_reps,
                )
                logger.info(f"Archive created: {archive_path}")
            except FileNotFoundError as e:
                logger.error(f"Source not found: {e}")
                if args.verbose:
                    raise
                return 1
            except ValueError as e:
                logger.error(f"Archive creation failed: {e}")
                if args.verbose:
                    raise
                return 1
            except Exception as e:
                logger.error(f"Unexpected error creating archive: {e}")
                if args.verbose:
                    raise
                return 1
            return

        elif args.archive_command == 'extract':
            try:
                # Default to a self-named folder derived from the archive name
                # so files are not scattered into the current directory.
                if args.output:
                    dest = args.output
                else:
                    from iops.archive.core import archive_extract_dirname
                    dest = Path.cwd() / archive_extract_dirname(args.archive)
                extracted_path = extract_archive(args.archive, dest, verify=not args.no_verify,
                                                 show_progress=not args.no_progress)
                logger.info(f"Extracted to: {extracted_path}")
            except FileNotFoundError as e:
                logger.error(f"Archive not found: {e}")
                if args.verbose:
                    raise
                return 1
            except ValueError as e:
                logger.error(f"Extraction failed: {e}")
                if args.verbose:
                    raise
                return 1
            except Exception as e:
                logger.error(f"Unexpected error extracting archive: {e}")
                if args.verbose:
                    raise
                return 1
            return

        else:
            # No subcommand provided
            logger.error("No archive subcommand specified. Use 'iops archive create' or 'iops archive extract'.")
            logger.info("Run 'iops archive --help' for more information.")
            return 1

    # ---- cache command ----
    if args.command == 'cache':
        from iops.cache import rebuild_cache

        if args.cache_command == 'create':
            from iops.cache import create_cache_from_csv

            try:
                param_columns = [c.strip() for c in args.params.split(',') if c.strip()]
                metric_columns = [c.strip() for c in args.metrics.split(',') if c.strip()]

                if not param_columns:
                    logger.error("--params must list at least one column")
                    return
                if not metric_columns:
                    logger.error("--metrics must list at least one column")
                    return

                # Determine output path
                if args.output:
                    output_path = args.output
                else:
                    output_path = args.csv_file.parent / f"{args.csv_file.stem}_cache.db"

                stats = create_cache_from_csv(
                    csv_file=args.csv_file,
                    output_db=output_path,
                    param_columns=param_columns,
                    metric_columns=metric_columns,
                    repetition_column=args.repetition_column,
                    delimiter=args.delimiter,
                    show_progress=not args.no_progress,
                    logger=logger,
                )

                logger.info("")
                logger.info(stats.summary())
                logger.info(f"Cache created: {output_path}")

            except FileNotFoundError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except ValueError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except Exception as e:
                logger.error(f"Unexpected error creating cache: {e}")
                if args.verbose:
                    raise
            return

        if args.cache_command == 'rebuild':
            try:
                # Parse exclude vars
                exclude_vars = []
                if args.exclude:
                    exclude_vars = [v.strip() for v in args.exclude.split(',') if v.strip()]

                # Parse add vars (format: VAR:TYPE=VALUE or VAR=VALUE)
                # Supported types: int, float, str, bool (default: str)
                add_vars = {}
                if args.add:
                    for item in args.add:
                        if '=' not in item:
                            logger.error(f"Invalid --add format: '{item}'. Expected VAR=VALUE or VAR:TYPE=VALUE")
                            return
                        var_part, var_value = item.split('=', 1)
                        var_part = var_part.strip()
                        var_value = var_value.strip()

                        # Check for type specification (VAR:TYPE)
                        if ':' in var_part:
                            var_name, var_type = var_part.rsplit(':', 1)
                            var_name = var_name.strip()
                            var_type = var_type.strip().lower()
                        else:
                            var_name = var_part
                            var_type = 'str'

                        if not var_name:
                            logger.error(f"Invalid --add format: '{item}'. Variable name cannot be empty")
                            return

                        # Convert value to specified type
                        try:
                            if var_type == 'int':
                                var_value = int(var_value)
                            elif var_type == 'float':
                                var_value = float(var_value)
                            elif var_type == 'bool':
                                if var_value.lower() in ('true', '1', 'yes'):
                                    var_value = True
                                elif var_value.lower() in ('false', '0', 'no'):
                                    var_value = False
                                else:
                                    logger.error(f"Invalid bool value: '{var_value}'. Use true/false, yes/no, or 1/0")
                                    return
                            elif var_type == 'str':
                                pass  # Keep as string
                            else:
                                logger.error(f"Unknown type '{var_type}'. Supported types: int, float, str, bool")
                                return
                        except ValueError as e:
                            logger.error(f"Cannot convert '{var_value}' to {var_type}: {e}")
                            return

                        add_vars[var_name] = var_value

                # Validate at least one operation is specified
                if not exclude_vars and not add_vars:
                    logger.error("At least one of --exclude or --add must be specified")
                    return

                # Determine output path
                if args.output:
                    output_path = args.output
                else:
                    source_stem = args.source.stem
                    output_path = args.source.parent / f"{source_stem}_rebuilt.db"

                stats = rebuild_cache(
                    source_db=args.source,
                    output_db=output_path,
                    exclude_vars=exclude_vars,
                    add_vars=add_vars,
                    logger=logger,
                )

                logger.info("")
                logger.info(stats.summary())
                logger.info(f"Rebuilt cache saved to: {output_path}")

            except FileNotFoundError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except ValueError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except Exception as e:
                logger.error(f"Unexpected error rebuilding cache: {e}")
                if args.verbose:
                    raise
            return

        elif args.cache_command == 'list':
            from iops.cache import list_cache_entries
            from iops.cache.inspect import display_cache_list
            import json as _json

            try:
                param_filters = {}
                if args.filter:
                    for f in args.filter:
                        if '=' not in f:
                            logger.error(f"Invalid filter format: '{f}' (expected VAR=VALUE)")
                            return
                        key, value = f.split('=', 1)
                        param_filters[key] = value

                entries = list_cache_entries(
                    db_path=args.source,
                    param_filters=param_filters or None,
                    limit=args.limit,
                )

                if args.json:
                    print(_json.dumps(entries, indent=2, default=str))
                else:
                    display_cache_list(
                        entries,
                        show_full=args.full,
                        hide_metrics=args.no_metrics,
                    )
            except FileNotFoundError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except Exception as e:
                logger.error(f"Unexpected error listing cache: {e}")
                if args.verbose:
                    raise
            return

        elif args.cache_command == 'show':
            from iops.cache import get_cache_entry, HashPrefixError
            from iops.cache.inspect import display_cache_entry
            import json as _json

            try:
                entry = get_cache_entry(args.source, args.hash)
                if args.json:
                    print(_json.dumps(entry, indent=2, default=str))
                else:
                    display_cache_entry(entry, show_full=args.full)
            except FileNotFoundError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except HashPrefixError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except Exception as e:
                logger.error(f"Unexpected error showing cache entry: {e}")
                if args.verbose:
                    raise
            return

        elif args.cache_command == 'stats':
            from iops.cache import get_cache_stats
            from iops.cache.inspect import display_cache_stats
            import json as _json

            try:
                stats = get_cache_stats(args.source)
                if args.json:
                    print(_json.dumps(stats, indent=2, default=str))
                else:
                    display_cache_stats(stats)
            except FileNotFoundError as e:
                logger.error(str(e))
                if args.verbose:
                    raise
            except Exception as e:
                logger.error(f"Unexpected error reading cache stats: {e}")
                if args.verbose:
                    raise
            return

        else:
            # No subcommand provided
            logger.error("No cache subcommand specified. Use 'iops cache create|list|show|stats|rebuild'.")
            logger.info("Run 'iops cache --help' for more information.")
            return

    # ---- convert command ----
    if args.command == 'convert':
        try:
            from iops.convert import convert_jube_to_iops
        except ImportError:
            logger.error(
                "JUBE library is required for conversion but is not installed.\n"
                "Install it with: pip install git+https://github.com/FZJ-JSC/JUBE.git"
            )
            return

        if not args.input_file.exists():
            logger.error(f"Input file not found: {args.input_file}")
            return

        try:
            result = convert_jube_to_iops(
                input_file=args.input_file,
                output_file=args.output,
                benchmark_name=args.benchmark,
                executor=args.executor,
                dry_run=args.dry_run,
                logger=logger,
            )
            if result:
                logger.info(f"Converted config written to: {result}")
        except ValueError as e:
            logger.error(str(e))
            if args.verbose:
                raise
        except Exception as e:
            logger.error(f"Conversion failed: {e}")
            if args.verbose:
                raise
        return

    # ---- run command ----
    if args.command == 'run':
        try:
            cfg = load_generic_config(args.config_file, logger=logger, dry_run=args.dry_run, machine=args.machine)
        except ConfigValidationError as e:
            logger.error(f"Configuration error: {e}")
            if args.verbose:
                raise
            return
        except Exception as e:
            logger.error(f"Failed to load configuration: {e}")
            if args.verbose:
                raise
            return

        # Validate --cache-only requires cache_file to be configured
        if getattr(args, 'cache_only', False) and not cfg.benchmark.cache_file:
            logger.error("--cache-only requires benchmark.cache_file to be configured in the YAML file")
            return

        log_execution_context(cfg, args, logger)

        # Check system probe compatibility (warns and disables if non-bash shell detected)
        check_system_probe_compatibility(cfg, logger)

        # Check resource sampler compatibility (warns and disables if non-bash shell detected)
        check_resource_sampler_compatibility(cfg, logger)

        runner = IOPSRunner(cfg=cfg, args=args)

        # Run in dry-run mode or normal mode
        try:
            if args.dry_run:
                runner.run_dry()
            else:
                runner.run()
        except KeyboardInterrupt:
            # run() handles metadata saving in its finally block
            return
        except ConfigValidationError as e:
            logger.error(f"Configuration error: {e}")
            if args.verbose:
                raise
            return



if __name__ == "__main__":
    import sys
    sys.exit(main())
