"""
IOPS Report Generator - Creates HTML reports with interactive plots.
"""

import base64
import html as html_module
import json
import logging
import re
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots
from pathlib import Path
from typing import Dict, List, Any, Optional
from datetime import datetime
from jinja2 import Template

from iops.deps import install_hint, is_available

PYARROW_AVAILABLE = is_available("parquet")   # parquet result files
KALEIDO_AVAILABLE = is_available("plots")     # static plot export

from iops.config.models import (
    ReportingConfig,
    ReportThemeConfig,
    PlotConfig,
    MetricPlotsConfig,
    SectionConfig,
    BestResultsConfig,
    PlotDefaultsConfig,
    GalleryConfig,
)


def _get_iops_version() -> str:
    """Load the IOPS version from the VERSION file."""
    version_file = Path(__file__).parent.parent / "VERSION"
    if version_file.exists():
        with version_file.open() as f:
            return f.read().strip()
    return "unknown"


def _get_logo_base64() -> Optional[str]:
    """Load the IOPS logo as a base64-encoded data URI."""
    logo_file = Path(__file__).parent.parent.parent / "logo.png"
    if logo_file.exists():
        try:
            with logo_file.open("rb") as f:
                logo_data = base64.b64encode(f.read()).decode("utf-8")
            return f"data:image/png;base64,{logo_data}"
        except Exception:
            return None
    return None


def _probe_stop_value(probe_data: dict) -> Any:
    """
    Read a probe's stop value, falling back to the pre-3.5.9 key name.

    Runs recorded by IOPS 3.5.8 and earlier stored this as 'failed_value',
    which assumed that stopping meant failure. Reports are generated from
    stored metadata, so old runs must keep rendering.
    """
    if 'stop_value' in probe_data:
        return probe_data['stop_value']
    return probe_data.get('failed_value')


def _probe_last_value_before_stop(probe_data: dict) -> Any:
    """Read a probe's last value before stopping, falling back to 'found_value'."""
    if 'last_value_before_stop' in probe_data:
        return probe_data['last_value_before_stop']
    return probe_data.get('found_value')


def _probe_frontier(probe_data: dict) -> List[dict]:
    """
    Read a staircase probe's frontier: one entry per escalation value.

    Empty for a plain adaptive probe, which has a single threshold rather
    than a frontier, and for runs recorded before escalating variables.
    """
    frontier = probe_data.get('frontier')
    return frontier if isinstance(frontier, list) else []


class ReportGenerator:
    """Generates HTML reports from IOPS benchmark results."""

    # Default Plotly config for interactive plots
    PLOTLY_CONFIG = {
        'displayModeBar': True,
        'scrollZoom': True,
        'modeBarButtonsToRemove': ['lasso2d', 'select2d'],
        'displaylogo': False,
        'responsive': True,
    }

    # Default color palette - 24 distinguishable colors for automatic assignment
    # Combines colors from Plotly, D3, and custom selections for good contrast
    DEFAULT_COLOR_PALETTE = [
        '#3498db',  # Blue
        '#e74c3c',  # Red
        '#2ecc71',  # Green
        '#9b59b6',  # Purple
        '#f39c12',  # Orange
        '#1abc9c',  # Teal
        '#e91e63',  # Pink
        '#00bcd4',  # Cyan
        '#8bc34a',  # Light Green
        '#ff5722',  # Deep Orange
        '#673ab7',  # Deep Purple
        '#009688',  # Dark Teal
        '#ffc107',  # Amber
        '#795548',  # Brown
        '#607d8b',  # Blue Grey
        '#cddc39',  # Lime
        '#ff9800',  # Orange
        '#03a9f4',  # Light Blue
        '#4caf50',  # Green
        '#f44336',  # Red
        '#9c27b0',  # Purple
        '#00796b',  # Dark Cyan
        '#c2185b',  # Dark Pink
        '#5d4037',  # Dark Brown
    ]

    @classmethod
    def get_color_palette(cls, n_colors: int, user_colors: Optional[List[str]] = None) -> List[str]:
        """
        Get a color palette with n colors.

        If user provides colors, those are used (cycling if needed).
        Otherwise, uses the default palette, generating additional colors if n > 24.

        Args:
            n_colors: Number of colors needed
            user_colors: Optional user-defined color list

        Returns:
            List of n hex color strings
        """
        if user_colors:
            # Use user colors, cycling if needed
            base_colors = user_colors
        else:
            base_colors = cls.DEFAULT_COLOR_PALETTE

        if n_colors <= len(base_colors):
            return base_colors[:n_colors]

        # Need more colors than available - cycle through and adjust lightness
        colors = list(base_colors)
        cycle = 1
        while len(colors) < n_colors:
            # Cycle through base colors with slight variation
            for base_color in base_colors:
                if len(colors) >= n_colors:
                    break
                # Adjust the color slightly for each cycle
                adjusted = cls._adjust_color_lightness(base_color, 0.15 * cycle)
                colors.append(adjusted)
            cycle += 1

        return colors[:n_colors]

    @staticmethod
    def _adjust_color_lightness(hex_color: str, factor: float) -> str:
        """
        Adjust the lightness of a hex color.

        Args:
            hex_color: Color in hex format (#RRGGBB)
            factor: Positive = lighter, negative = darker

        Returns:
            Adjusted color in hex format
        """
        # Remove # if present
        hex_color = hex_color.lstrip('#')

        # Parse RGB
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)

        # Adjust (move towards white if factor > 0, towards black if < 0)
        if factor > 0:
            r = min(255, int(r + (255 - r) * factor))
            g = min(255, int(g + (255 - g) * factor))
            b = min(255, int(b + (255 - b) * factor))
        else:
            r = max(0, int(r * (1 + factor)))
            g = max(0, int(g * (1 + factor)))
            b = max(0, int(b * (1 + factor)))

        return f'#{r:02x}{g:02x}{b:02x}'

    def _get_user_colors(self) -> Optional[List[str]]:
        """
        Get user-defined colors from report config if available.

        Returns:
            List of color hex strings if user defined them, None otherwise
        """
        if self.report_config and self.report_config.theme and self.report_config.theme.colors:
            return self.report_config.theme.colors
        return None

    def __init__(
        self,
        workdir: Path,
        report_config: Optional[ReportingConfig] = None,
        export_plots: bool = False,
        plot_format: str = 'pdf'
    ):
        """
        Initialize report generator.

        Args:
            workdir: Path to the benchmark working directory (e.g., /path/to/run_001)
            report_config: Optional reporting configuration (overrides metadata config)
            export_plots: Whether to export plots as image files
            plot_format: Image format for exported plots (pdf, png, svg, jpg, webp)
        """
        self.workdir = Path(workdir)
        # Try new filename first, fall back to legacy for backward compatibility
        self.metadata_path = self.workdir / "__iops_run_metadata.json"
        if not self.metadata_path.exists():
            legacy_path = self.workdir / "run_metadata.json"
            if legacy_path.exists():
                self.metadata_path = legacy_path
        self.metadata: Optional[Dict[str, Any]] = None
        self.df: Optional[pd.DataFrame] = None
        self.report_config: Optional[ReportingConfig] = report_config
        self.export_plots: bool = export_plots
        self.plot_format: str = plot_format
        self.plots_dir: Optional[Path] = None
        self._plot_counter: int = 0
        self._command_index: Optional[Dict[Any, str]] = None

    def load_metadata(self):
        """Load runtime metadata and reporting configuration."""
        if not self.metadata_path.exists():
            raise FileNotFoundError(
                f"Metadata file not found: {self.metadata_path}\n"
                "Make sure you ran the benchmark with the latest version that saves metadata."
            )

        with open(self.metadata_path, 'r') as f:
            self.metadata = json.load(f)

        # Check version compatibility
        self.run_version = self.metadata.get('iops_version', 'unknown')
        self.report_version = _get_iops_version()
        self._check_version_compatibility()

        # Load reporting config with priority: override > metadata > legacy defaults
        if self.report_config is None:
            if 'reporting' in self.metadata and self.metadata['reporting'] is not None:
                # Modern metadata: load reporting config
                self.report_config = self._deserialize_reporting_config(
                    self.metadata['reporting']
                )
            else:
                # Legacy metadata: use defaults matching old behavior
                self.report_config = self._create_legacy_defaults()

    def _check_version_compatibility(self):
        """Check and warn about version mismatches between run and report generation."""
        if self.run_version == 'unknown':
            print(f"WARNING: Run metadata does not contain IOPS version info (created with older IOPS version)")
            return

        if self.run_version != self.report_version:
            # Parse major.minor versions for compatibility check
            try:
                run_parts = self.run_version.split('.')
                report_parts = self.report_version.split('.')
                run_major_minor = (int(run_parts[0]), int(run_parts[1]))
                report_major_minor = (int(report_parts[0]), int(report_parts[1]))

                if run_major_minor != report_major_minor:
                    print(f"WARNING: Version mismatch detected!")
                    print(f"  - Benchmark was run with IOPS v{self.run_version}")
                    print(f"  - Report is being generated with IOPS v{self.report_version}")
                    print(f"  Some features may not be compatible.")
            except (ValueError, IndexError):
                # Can't parse versions, just warn about difference
                print(f"WARNING: Version mismatch - run: v{self.run_version}, report: v{self.report_version}")

    def load_results(self):
        """Load benchmark results from the output file."""
        if self.metadata is None:
            raise ValueError("Metadata not loaded. Call load_metadata() first.")

        output_info = self.metadata['output']
        output_path = Path(output_info['path'])

        # Resolve relative paths against workdir (for portable workdirs)
        if not output_path.is_absolute():
            output_path = self.workdir / output_path

        if not output_path.exists():
            raise FileNotFoundError(f"Results file not found: {output_path}")

        # Load based on file type
        if output_info['type'] == 'csv':
            self.df = pd.read_csv(output_path)
        elif output_info['type'] == 'parquet':
            if not PYARROW_AVAILABLE:
                raise ImportError(
                    "pyarrow is required for parquet output. "
                    "Install it with: pip install pyarrow\n"
                    f"Or install iops with parquet support: {install_hint(['parquet'])}"
                )
            self.df = pd.read_parquet(output_path)
        elif output_info['type'] == 'sqlite':
            import sqlite3
            conn = sqlite3.connect(output_path)
            table = output_info['table'] or 'results'
            self.df = pd.read_sql_query(f"SELECT * FROM {table}", conn)
            conn.close()
        else:
            raise ValueError(f"Unsupported output type: {output_info['type']}")

        # Filter only successful executions
        if 'metadata.__executor_status' in self.df.columns:
            self.df = self.df[self.df['metadata.__executor_status'] == 'SUCCEEDED'].copy()

        # Merge resource sampling metrics (from __iops_resource_summary.csv)
        self._merge_resource_metrics()

        # Validate and filter metrics to only those available in results
        self._validate_and_filter_metrics()

    def _merge_resource_metrics(self):
        """
        Merge resource sampling metrics into the main results DataFrame.

        Loads __iops_resource_summary.csv and joins its metric columns into
        self.df with 'metrics.' prefix, making them available to the custom
        plots system alongside benchmark metrics.

        Joins on execution_id and repetition. Resource columns that are user
        variables or identifiers are excluded (only metric columns are merged).
        """
        summary_path = self.workdir / self._RESOURCE_SUMMARY_FILENAME
        if not summary_path.exists():
            return

        try:
            resource_df = pd.read_csv(summary_path)
        except Exception:
            return

        if resource_df.empty:
            return

        # Identify which columns are resource metrics (not identifiers or user vars)
        existing_var_cols = {col.replace('vars.', '') for col in self.df.columns if col.startswith('vars.')}
        non_metric_cols = {"execution_id", "repetition"} | existing_var_cols

        metric_cols = [c for c in resource_df.columns if c not in non_metric_cols]
        if not metric_cols:
            return

        # Build join keys: map resource_df execution_id format to results DataFrame format
        # Resource CSV uses "exec_0001", results use integer or string execution_id
        join_cols = ["execution_id", "repetition"] if "repetition" in resource_df.columns else ["execution_id"]

        # Rename metric columns to use metrics.* prefix
        rename_map = {col: f"metrics.{col}" for col in metric_cols}
        resource_subset = resource_df[join_cols + metric_cols].rename(columns=rename_map)

        # Normalize execution_id format for joining
        if 'execution.execution_id' in self.df.columns:
            # Results use "execution.execution_id", resource uses "execution_id"
            resource_subset = resource_subset.rename(columns={"execution_id": "execution.execution_id"})
            join_key = "execution.execution_id"
        else:
            join_key = "execution_id"

        # Normalize repetition column name
        if "execution.repetition" in self.df.columns and "repetition" in resource_subset.columns:
            resource_subset = resource_subset.rename(columns={"repetition": "execution.repetition"})

        # Determine actual join columns present in both DataFrames
        actual_join_cols = [c for c in resource_subset.columns if c in self.df.columns and not c.startswith("metrics.")]

        if not actual_join_cols:
            return

        # Normalize the execution-id join key to a common representation.
        # The resource summary stores zero-padded folder-style ids ("exec_0002"),
        # while the results DataFrame stores raw integers (2). Merging directly
        # raises "trying to merge on int64 and object columns". Coerce both sides
        # to the numeric execution number so the join keys are comparable.
        if join_key in actual_join_cols:
            self.df[join_key] = self.df[join_key].map(self._execution_id_to_int)
            resource_subset[join_key] = resource_subset[join_key].map(self._execution_id_to_int)

        # Merge (left join to preserve all results rows)
        self.df = self.df.merge(resource_subset, on=actual_join_cols, how='left')

    def _validate_and_filter_metrics(self):
        """
        Validate that metrics in metadata exist in results and filter out missing ones.

        This handles cases where:
        - Metrics were added to config after a run was executed
        - Parser returned None for a metric (doesn't create column)
        - Configuration was updated but old results are being analyzed
        """
        logger = logging.getLogger(__name__)

        # Get available metric columns from results
        available_metrics = set([
            col.replace('metrics.', '')
            for col in self.df.columns
            if col.startswith('metrics.')
        ])

        # Get declared metrics from metadata
        declared_metrics = set([m['name'] for m in self.metadata['metrics']])

        # Identify missing metrics
        missing_metrics = declared_metrics - available_metrics

        if missing_metrics:
            # Log warning about missing metrics
            logger.warning(
                f"Metrics declared in metadata but not found in results (will be skipped): "
                f"{sorted(missing_metrics)}"
            )
            logger.info(
                f"Generating report with {len(available_metrics)} of "
                f"{len(declared_metrics)} declared metrics"
            )

            # Filter metadata to only include available metrics
            self.metadata['metrics'] = [
                m for m in self.metadata['metrics']
                if m['name'] in available_metrics
            ]

            # Filter reporting config to skip plots for missing metrics
            if self.report_config and self.report_config.metrics:
                # Remove metric configurations for missing metrics
                filtered_metrics = {
                    metric_name: metric_config
                    for metric_name, metric_config in self.report_config.metrics.items()
                    if metric_name in available_metrics
                }
                self.report_config.metrics = filtered_metrics

                # Log which plot configurations were removed
                removed_metrics = set(self.report_config.metrics.keys()) - set(filtered_metrics.keys())
                if removed_metrics:
                    logger.warning(
                        f"Removed plot configurations for missing metrics: {sorted(removed_metrics)}"
                    )

    def _get_swept_vars(self) -> List[str]:
        """Get list of variables that were swept."""
        swept_vars = []
        for var_name, var_info in self.metadata['variables'].items():
            if var_info.get('swept', False):
                swept_vars.append(var_name)
        return swept_vars

    def _get_search_driven_vars(self) -> List[str]:
        """
        Get variables whose values the search itself chooses.

        Adaptive and escalating variables are not swept, so they never appear
        in the Cartesian product, but they do vary across executions and are
        usually the most interesting axis in an adaptive run.
        """
        driven = []
        for var_name, var_info in self.metadata['variables'].items():
            if var_info.get('adaptive') or var_info.get('escalate'):
                driven.append(var_name)
        return driven

    def _get_report_vars(self) -> List[str]:
        """
        Get list of variables to use for report generation.

        Priority:
        1. Use report_vars from benchmark config if specified
        2. Otherwise, use numeric swept variables plus the variables driven by
           the search (adaptive, escalating). An adaptive config need not have
           any swept variables at all, in which case the adaptive axis is the
           only thing there is to plot against.
        3. Exclude string variables by default (they don't plot well)
        """
        # Check if report_vars is explicitly specified
        report_vars = self.metadata['benchmark'].get('report_vars')

        if report_vars is not None:
            # Use explicitly specified variables
            return report_vars

        # Default: numeric variables only (bool treated as 0/1)
        candidates = self._get_swept_vars() + self._get_search_driven_vars()
        numeric_vars = []

        for var_name in candidates:
            if var_name in numeric_vars:
                continue
            var_type = self.metadata['variables'][var_name].get('type', '')
            if var_type in ['int', 'float', 'bool']:
                numeric_vars.append(var_name)

        return numeric_vars

    def _get_metrics(self) -> List[str]:
        """Get the benchmark metrics produced by parser scripts.

        Resource sampling metrics (cpu_avg_pct, mem_peak_gb, etc.) and PAPI
        hardware-counter metrics are recorded in the metadata so they remain
        available for custom plots, but they are not benchmark metrics and must
        not appear in the standard metric sections (summary, best
        configurations, search evolution, variable analysis). They have their
        own dedicated sections. Filter them out here using the sentinel scripts
        set by the runner.

        Parser-less run with the PAPI probe: a few PAPI metrics stand in for
        the benchmark metrics so the report can still be built. These are the
        Bayesian ``objective_metric`` (if it is a registered PAPI metric), then
        every ``papi_*_real_time_nsec`` and ``papi_ranks_reported`` in metadata
        order, without duplicates. If none of these exist, all PAPI metrics are
        used. Every PAPI metric stays in the Hardware Counters section.
        """
        metrics = [
            m['name'] for m in self.metadata['metrics']
            if m.get('script') not in (self._RESOURCE_SAMPLING_SCRIPT, self._PAPI_SCRIPT)
        ]
        if not metrics:
            metrics = self._papi_fallback_metrics()
        return metrics

    def _papi_metric_names(self) -> List[str]:
        """Names of the PAPI probe metrics registered in run metadata, in order."""
        return [
            m['name'] for m in self.metadata.get('metrics', [])
            if m.get('script') == self._PAPI_SCRIPT
        ]

    def _papi_fallback_metrics(self) -> List[str]:
        """Benchmark metrics of a parser-less PAPI run (see _get_metrics)."""
        papi = self._papi_metric_names()
        bayesian = (self.metadata.get('benchmark') or {}).get('bayesian_config') or {}
        objective = bayesian.get('objective_metric') or bayesian.get('target_metric')
        selected = [objective] if objective in papi else []
        selected += [
            n for n in papi
            if n.endswith("_real_time_nsec") or n == "papi_ranks_reported"
        ]
        selected = list(dict.fromkeys(selected))
        return selected or papi

    # Sentinel script marking resource sampling metrics in run metadata.
    # Kept in sync with iops.execution.runner.RESOURCE_SAMPLING_SCRIPT.
    _RESOURCE_SAMPLING_SCRIPT = "__iops_resource_sampling"

    # Sentinel script marking PAPI hardware-counter metrics in run metadata.
    # Kept in sync with iops.execution.runner.PAPI_SCRIPT.
    _PAPI_SCRIPT = "__iops_papi"

    def _get_var_column(self, var_name: str) -> str:
        """Get the column name for a variable in the dataframe."""
        return f'vars.{var_name}'

    def _get_metric_column(self, metric_name: str) -> str:
        """Get the column name for a metric in the dataframe."""
        return f'metrics.{metric_name}'

    @staticmethod
    def _to_python_list(data):
        """
        Convert array-like data to Python list with native types.

        Plotly 6.x uses binary encoding (bdata/dtype) for numpy arrays which can
        cause blank plots in some browsers. Converting to plain Python lists with
        native Python types ensures compatibility.
        """
        import numpy as np

        # Convert to list first
        if hasattr(data, 'values'):
            result = data.values.tolist()
        elif hasattr(data, 'tolist'):
            result = data.tolist()
        else:
            result = list(data) if hasattr(data, '__iter__') else data

        # Ensure all elements are native Python types (not numpy scalars)
        if isinstance(result, list):
            converted = []
            for item in result:
                if isinstance(item, (np.integer, np.floating)):
                    converted.append(item.item())
                elif isinstance(item, np.ndarray):
                    converted.append(item.tolist())
                else:
                    converted.append(item)
            return converted
        return result

    def _fig_to_html(self, fig: go.Figure, div_id: str = None, plot_name: str = None) -> str:
        """
        Convert a Plotly figure to HTML with standard config for interactivity.
        Also saves the figure as an image file if plots_dir is set.

        Args:
            fig: Plotly figure to convert
            div_id: Optional div ID for the plot
            plot_name: Optional name for the image file (without extension)

        Returns:
            HTML string with the plot
        """
        # Save as image if plots directory is configured and kaleido is available
        if self.plots_dir is not None and KALEIDO_AVAILABLE:
            self._plot_counter += 1
            if plot_name:
                # Sanitize plot name for filename
                safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in plot_name)
                image_filename = f"{self._plot_counter:03d}_{safe_name}.{self.plot_format}"
            else:
                image_filename = f"{self._plot_counter:03d}_plot.{self.plot_format}"

            image_path = self.plots_dir / image_filename
            try:
                fig.write_image(image_path, format=self.plot_format, width=1200, height=800)
            except Exception as e:
                logging.getLogger(__name__).debug(f"Could not save {self.plot_format.upper()} plot: {e}")

        kwargs = {
            'full_html': False,
            'include_plotlyjs': False,
            'config': self.PLOTLY_CONFIG,
        }
        if div_id:
            kwargs['div_id'] = div_id
        return fig.to_html(**kwargs)

    def _render_command(self, var_values: Dict[str, Any]) -> str:
        """
        Render the command template with given variable values.

        Args:
            var_values: Dictionary mapping variable names to their values

        Returns:
            Rendered command string
        """
        try:
            command_template = self.metadata['command']['template']
            template = Template(command_template)
            rendered = template.render(**var_values)
            return rendered.strip()
        except Exception as e:
            return f"[Error rendering command: {e}]"

    @staticmethod
    def _execution_id_to_int(execution_id: Any) -> Optional[int]:
        """Extract the numeric execution number from an execution id.

        Handles both raw integers (e.g. 17, as stored in the results dataframe)
        and zero-padded folder-style ids (e.g. "exec_0017", as used in the
        index). Returns None when no number can be parsed.
        """
        if isinstance(execution_id, (int,)) and not isinstance(execution_id, bool):
            return int(execution_id)
        text = str(execution_id)
        match = re.search(r'(\d+)\s*$', text)
        return int(match.group(1)) if match else None

    def _load_command_index(self) -> Dict[Any, str]:
        """Load and cache the per-execution commands from __iops_index.json.

        The index stores the exact command that was generated for each
        execution, including runtime-only references such as
        ``{{ inputs.<name>.path }}`` that cannot be reconstructed from the
        swept variables alone. Returns a mapping keyed by both the raw id
        (``"exec_0017"``) and the normalized integer (``17``) so it can be
        matched against either representation.
        """
        if self._command_index is not None:
            return self._command_index

        index: Dict[Any, str] = {}
        index_path = self.workdir / "__iops_index.json"
        if index_path.exists():
            try:
                with open(index_path, 'r') as f:
                    data = json.load(f)
                for execution_id, entry in (data.get('executions') or {}).items():
                    command = entry.get('command')
                    if not command:
                        continue
                    index[execution_id] = command
                    num = self._execution_id_to_int(execution_id)
                    if num is not None:
                        index.setdefault(num, command)
            except (json.JSONDecodeError, OSError):
                pass

        self._command_index = index
        return self._command_index

    def _command_for_execution_id(self, execution_id: Any) -> Optional[str]:
        """Return the recorded command for an execution id, or None."""
        index = self._load_command_index()
        if execution_id in index:
            return index[execution_id]
        num = self._execution_id_to_int(execution_id)
        if num is not None and num in index:
            return index[num]
        return None

    def _deserialize_reporting_config(self, data: Dict[str, Any]) -> ReportingConfig:
        """Deserialize reporting config from metadata JSON."""
        def deserialize_plot(plot_data):
            return PlotConfig(
                type=plot_data['type'],
                x_var=plot_data.get('x_var'),
                y_var=plot_data.get('y_var'),
                z_metric=plot_data.get('z_metric'),
                group_by=plot_data.get('group_by'),
                color_by=plot_data.get('color_by'),
                size_by=plot_data.get('size_by'),
                title=plot_data.get('title'),
                xaxis_label=plot_data.get('xaxis_label'),
                yaxis_label=plot_data.get('yaxis_label'),
                log_x=plot_data.get('log_x', False),
                log_y=plot_data.get('log_y', False),
                xaxis_range=plot_data.get('xaxis_range'),
                yaxis_range=plot_data.get('yaxis_range'),
                colorscale=plot_data.get('colorscale', 'Viridis'),
                show_error_bars=plot_data.get('show_error_bars', True),
                show_outliers=plot_data.get('show_outliers', True),
                height=plot_data.get('height'),
                width=plot_data.get('width'),
                per_variable=plot_data.get('per_variable', False),
                include_metric=plot_data.get('include_metric', True),
                # Coverage heatmap options
                row_vars=plot_data.get('row_vars'),
                col_var=plot_data.get('col_var'),
                aggregation=plot_data.get('aggregation', 'mean'),
                show_missing=plot_data.get('show_missing', True),
                sort_rows_by=plot_data.get('sort_rows_by', 'index'),
                sort_cols_by=plot_data.get('sort_cols_by', 'index'),
                sort_ascending=plot_data.get('sort_ascending', False),
            )

        theme = ReportThemeConfig(
            style=data.get('theme', {}).get('style', 'plotly_white'),
            colors=data.get('theme', {}).get('colors'),
            font_family=data.get('theme', {}).get('font_family', 'Segoe UI, sans-serif'),
        )

        sections = SectionConfig(
            test_summary=data.get('sections', {}).get('test_summary', True),
            best_results=data.get('sections', {}).get('best_results', True),
            variable_impact=data.get('sections', {}).get('variable_impact', True),
            parallel_coordinates=data.get('sections', {}).get('parallel_coordinates', True),
            bayesian_evolution=data.get('sections', {}).get('bayesian_evolution', True),
            bayesian_parameter_evolution=data.get('sections', {}).get('bayesian_parameter_evolution', False),
            resource_sampling=data.get('sections', {}).get('resource_sampling', True),
            custom_plots=data.get('sections', {}).get('custom_plots', True),
            gallery=data.get('sections', {}).get('gallery', True),
            versions=data.get('sections', {}).get('versions', True),
            hardware_counters=data.get('sections', {}).get('hardware_counters', True),
        )

        gallery_data = data.get('gallery') or {}
        gallery = GalleryConfig(
            enabled=gallery_data.get('enabled', False),
            folder=gallery_data.get('folder', 'images'),
            sources=gallery_data.get('sources'),
            pattern=gallery_data.get('pattern', '*.png'),
            max_width=gallery_data.get('max_width'),
            caption_vars=gallery_data.get('caption_vars'),
            title=gallery_data.get('title', 'Image Gallery'),
        )

        best_results = BestResultsConfig(
            top_n=data.get('best_results', {}).get('top_n', 5),
            show_command=data.get('best_results', {}).get('show_command', True),
            min_samples=data.get('best_results', {}).get('min_samples', 1),
        )

        plot_defaults = PlotDefaultsConfig(
            height=data.get('plot_defaults', {}).get('height', 500),
            width=data.get('plot_defaults', {}).get('width'),
            margin=data.get('plot_defaults', {}).get('margin'),
        )

        metrics = {}
        for metric_name, metric_data in data.get('metrics', {}).items():
            plots = [deserialize_plot(p) for p in metric_data.get('plots', [])]
            metrics[metric_name] = MetricPlotsConfig(plots=plots)

        default_plots = [deserialize_plot(p) for p in data.get('default_plots', [])]

        output_dir = None
        if data.get('output_dir'):
            output_dir = Path(data['output_dir'])

        return ReportingConfig(
            enabled=data.get('enabled', False),
            output_dir=output_dir,
            output_filename=data.get('output_filename', 'analysis_report.html'),
            theme=theme,
            sections=sections,
            best_results=best_results,
            metrics=metrics,
            default_plots=default_plots,
            plot_defaults=plot_defaults,
            gallery=gallery,
        )

    def _create_legacy_defaults(self) -> ReportingConfig:
        """Create default config matching legacy behavior for old workdirs."""
        return ReportingConfig(
            enabled=False,  # Wasn't auto-generated before
            sections=SectionConfig(
                test_summary=True,
                best_results=True,
                variable_impact=True,
                parallel_coordinates=True,
                bayesian_evolution=True,
                bayesian_parameter_evolution=False,  # Disabled by default
                resource_sampling=True,
                custom_plots=True,  # Will use legacy plots
            ),
            metrics={},  # Empty triggers legacy plot generation
            default_plots=[],  # Empty triggers legacy plots
            theme=ReportThemeConfig(),
            best_results=BestResultsConfig(),
            plot_defaults=PlotDefaultsConfig(),
        )

    def _calculate_total_execution_time(self) -> tuple[Optional[float], Optional[str]]:
        """
        Calculate total execution time from first test start to last test end.
        Excludes cached results to avoid mixing timestamps from different runs.

        Returns:
            Tuple of (seconds, formatted_string) or (None, None) if timestamps unavailable
        """
        try:
            # Filter out cached results (they have timestamps from previous runs)
            df_executed = self.df.copy()
            if 'metadata.__cached' in df_executed.columns:
                df_executed = df_executed[df_executed['metadata.__cached'] != True]

            # If all results were cached, we can't calculate execution time for this run
            if len(df_executed) == 0:
                return None, None

            # Use submission_time for wall-clock calculation (earliest submission to latest completion)
            submission_col = 'metadata.__submission_time'
            start_times = pd.to_datetime(df_executed.get(submission_col, pd.Series()), errors='coerce')
            end_times = pd.to_datetime(df_executed['metadata.__end'], errors='coerce')

            if start_times.isna().all() or end_times.isna().all():
                return None, None

            first_start = start_times.min()
            last_end = end_times.max()

            total_seconds = (last_end - first_start).total_seconds()

            # Format as human-readable
            hours = int(total_seconds // 3600)
            minutes = int((total_seconds % 3600) // 60)
            seconds = int(total_seconds % 60)

            if hours > 0:
                formatted = f"{hours}h {minutes}m {seconds}s"
            elif minutes > 0:
                formatted = f"{minutes}m {seconds}s"
            else:
                formatted = f"{seconds}s"

            return total_seconds, formatted

        except Exception as e:
            return None, None

    def _calculate_total_core_hours(self) -> Optional[float]:
        """
        Calculate total core-hours consumed by all tests.

        Prefers duration_seconds from sysinfo (actual script execution time) over
        __job_start/__end timestamps. Falls back to __submission_time if __job_start
        is not available.

        Returns:
            Total core-hours or None if cannot be calculated
        """
        try:
            cores_expr = self.metadata['benchmark'].get('cores_expr')
            if not cores_expr:
                return None

            # Check for sysinfo duration_seconds column (preferred - accurate execution time)
            sysinfo_duration_col = 'metadata.__sysinfo.duration_seconds'
            has_sysinfo_duration = sysinfo_duration_col in self.df.columns

            # Parse timestamps as fallback
            # Prefer __job_start (actual job start) over __submission_time (includes queue wait)
            job_start_col = 'metadata.__job_start'
            submission_col = 'metadata.__submission_time'
            if job_start_col in self.df.columns:
                start_times = pd.to_datetime(self.df[job_start_col], errors='coerce')
                # Fall back to submission_time where job_start is missing
                if submission_col in self.df.columns:
                    submission_times = pd.to_datetime(self.df[submission_col], errors='coerce')
                    start_times = start_times.fillna(submission_times)
            else:
                start_times = pd.to_datetime(self.df.get(submission_col, pd.Series()), errors='coerce')
            end_times = pd.to_datetime(self.df['metadata.__end'], errors='coerce')

            # Calculate duration for each test in hours
            # Prefer sysinfo duration_seconds, fall back to timestamps
            if has_sysinfo_duration:
                # Use sysinfo duration_seconds where available, fall back to timestamps
                sysinfo_durations = pd.to_numeric(self.df[sysinfo_duration_col], errors='coerce')
                timestamp_durations = (end_times - start_times).dt.total_seconds()
                # Use sysinfo where valid, otherwise use timestamp duration
                durations_seconds = sysinfo_durations.fillna(timestamp_durations)
                durations_hours = durations_seconds / 3600.0
            else:
                # No sysinfo available, use timestamps
                if start_times.isna().all() or end_times.isna().all():
                    return None
                durations_hours = (end_times - start_times).dt.total_seconds() / 3600.0

            # Calculate cores for each test using cores_expr
            template = Template(cores_expr)
            total_core_hours = 0.0

            # Pair each row with its own duration positionally. The DataFrame
            # index may have gaps (rows are filtered to SUCCEEDED at load
            # time), so label-based iteration combined with positional access
            # would mismatch rows and durations.
            for (_, row), duration_hours in zip(self.df.iterrows(), durations_hours):
                # Extract variable values for this row
                var_values = {}
                for var_name in self.metadata['variables'].keys():
                    col = self._get_var_column(var_name)
                    if col in self.df.columns:
                        var_values[var_name] = row[col]

                # Render cores expression
                try:
                    cores_str = template.render(**var_values)
                    cores = eval(cores_str)  # Safe here as we control the template
                    if pd.notna(duration_hours):
                        core_hours = cores * duration_hours
                        total_core_hours += core_hours
                except Exception:
                    continue

            return total_core_hours

        except Exception as e:
            return None

    def _calculate_average_cores(self) -> Optional[float]:
        """
        Calculate average number of cores used per test.

        Returns:
            Average cores or None if cannot be calculated
        """
        try:
            cores_expr = self.metadata['benchmark'].get('cores_expr')
            if not cores_expr:
                return None

            template = Template(cores_expr)
            total_cores = 0
            count = 0

            for idx, row in self.df.iterrows():
                # Extract variable values for this row
                var_values = {}
                for var_name in self.metadata['variables'].keys():
                    col = self._get_var_column(var_name)
                    if col in self.df.columns:
                        var_values[var_name] = row[col]

                # Render cores expression
                try:
                    cores_str = template.render(**var_values)
                    cores = eval(cores_str)  # Safe here as we control the template
                    total_cores += cores
                    count += 1
                except Exception:
                    continue

            return total_cores / count if count > 0 else None

        except Exception as e:
            return None

    def generate_report(self, output_path: Optional[Path] = None) -> Path:
        """
        Generate complete HTML report with all plots.

        Args:
            output_path: Path for output HTML file. If None, the location is
                taken from the reporting config (output_dir/output_filename),
                falling back to workdir/analysis_report.html.

        Returns:
            Path to generated HTML file
        """
        if self.metadata is None or self.df is None:
            raise ValueError("Load metadata and results first")

        if output_path is None:
            base_dir = (self.report_config.output_dir if self.report_config else None) or self.workdir
            filename = (
                self.report_config.output_filename
                if self.report_config and self.report_config.output_filename
                else "analysis_report.html"
            )
            output_path = Path(base_dir) / filename

        # Create plots directory for image exports (only if explicitly requested and kaleido is available)
        if self.export_plots:
            if KALEIDO_AVAILABLE:
                self.plots_dir = self.workdir / "__iops_plots"
                self.plots_dir.mkdir(exist_ok=True)
                self._plot_counter = 0
            else:
                logging.getLogger(__name__).warning(
                    "Plot export requested but kaleido is not installed. "
                    f"Install with: {install_hint(['plots'])}"
                )

        # Get report variables and metrics
        report_vars = self._get_report_vars()
        metrics = self._get_metrics()

        if not report_vars:
            raise ValueError("No report variables found. Either specify report_vars in config or ensure you have numeric swept variables.")
        if not metrics:
            raise ValueError("No metrics found in metadata")

        # Build HTML report
        html_parts = []
        html_parts.append(self._generate_header())

        # Summary statistics first
        html_parts.append(self._generate_summary_section(report_vars, metrics))

        # System environment (if collected from compute nodes)
        sys_env_html = self._generate_system_environment_section()
        if sys_env_html:
            html_parts.append(sys_env_html)

        # Captured software versions (if the version probe ran)
        versions_html = self._generate_versions_section()
        if versions_html:
            html_parts.append(versions_html)

        # Best configurations immediately after summary
        html_parts.append(self._generate_best_configs_section(metrics, report_vars))

        # Add search evolution section
        search_method = self.metadata['benchmark'].get('search_method', '').lower()
        if search_method == 'bayesian':
            html_parts.append(self._generate_bayesian_optimization_section(metrics, report_vars))
        elif search_method == 'random':
            html_parts.append(self._generate_random_search_section(metrics, report_vars))
        elif search_method == 'adaptive':
            html_parts.append(self._generate_adaptive_probing_section(metrics, report_vars))
        else:
            # Exhaustive or other search methods
            html_parts.append(self._generate_exhaustive_search_section(metrics, report_vars))

        # Add comprehensive variable analysis section
        html_parts.append(self._generate_variable_analysis_section(metrics, report_vars))

        # Resource sampling analysis (CPU/memory and GPU metrics from probes)
        resource_html = self._generate_resource_sampling_section(report_vars)
        if resource_html:
            html_parts.append(resource_html)

        # Hardware counters (PAPI probe)
        hw_html = self._generate_hardware_counters_section(report_vars)
        if hw_html:
            html_parts.append(hw_html)

        # Custom plots defined by user in reporting config
        html_parts.append(self._generate_custom_plots_section(metrics, report_vars))

        # Per-test image gallery (e.g. simulation thumbnails) defined in reporting.gallery
        gallery_html = self._generate_gallery_section(report_vars)
        if gallery_html:
            html_parts.append(gallery_html)

        # Original YAML configuration (collapsible)
        config_html = self._generate_config_section()
        if config_html:
            html_parts.append(config_html)

        html_parts.append(self._generate_footer())

        # Combine and save
        html_content = "\n".join(html_parts)
        with open(output_path, 'w') as f:
            f.write(html_content)

        return output_path

    def _generate_header(self) -> str:
        """Generate HTML header."""
        benchmark_name = html_module.escape(str(self.metadata['benchmark']['name']))
        timestamp = html_module.escape(str(self.metadata['benchmark']['timestamp']))
        logo_data_uri = _get_logo_base64()

        # Build logo HTML if available
        logo_html = ""
        if logo_data_uri:
            logo_html = f'<img src="{logo_data_uri}" alt="IOPS Logo" class="report-logo">'

        return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>{benchmark_name} - Analysis Report</title>
    <script src="https://cdn.plot.ly/plotly-2.26.0.min.js"></script>
    <style>
        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            margin: 0;
            padding: 20px;
            background-color: #f5f5f5;
        }}
        .container {{
            max-width: 1400px;
            margin: 0 auto;
            background-color: white;
            padding: 30px;
            box-shadow: 0 2px 10px rgba(0,0,0,0.1);
            border-radius: 8px;
        }}
        .report-header {{
            display: flex;
            align-items: center;
            gap: 20px;
            border-bottom: 3px solid #3498db;
            padding-bottom: 15px;
            margin-bottom: 20px;
        }}
        .report-logo {{
            height: 64px;
            width: auto;
        }}
        h1 {{
            color: #2c3e50;
            margin: 0;
            flex-grow: 1;
        }}
        h2 {{
            color: #34495e;
            margin-top: 40px;
            border-bottom: 2px solid #95a5a6;
            padding-bottom: 8px;
        }}
        h3 {{
            color: #555;
            margin-top: 25px;
        }}
        .info-box {{
            background-color: #ecf0f1;
            padding: 15px;
            border-radius: 5px;
            margin: 20px 0;
        }}
        .info-box p {{
            margin: 5px 0;
        }}
        table {{
            border-collapse: collapse;
            width: 100%;
            margin: 20px 0;
        }}
        th, td {{
            border: 1px solid #ddd;
            padding: 12px;
            text-align: left;
        }}
        th {{
            background-color: #3498db;
            color: white;
        }}
        tr:nth-child(even) {{
            background-color: #f9f9f9;
        }}
        tr:hover {{
            background-color: #f5f5f5;
        }}
        .status-succeeded {{ color: #27ae60; font-weight: bold; }}
        .status-failed, .status-error {{ color: #e74c3c; font-weight: bold; }}
        .status-skipped {{ color: #f39c12; font-weight: bold; }}
        .status-pending, .status-running, .status-unknown {{ color: #7f8c8d; font-weight: bold; }}
        .section-header td {{
            background-color: transparent;
            border-bottom: 2px solid #3498db;
            padding: 8px 0 0 0;
            height: 0;
            line-height: 0;
        }}
        details {{
            margin: 15px 0;
        }}
        details summary {{
            cursor: pointer;
            padding: 10px 15px;
            background-color: #f8f9fa;
            border: 1px solid #ddd;
            border-radius: 4px;
            font-weight: 500;
            color: #34495e;
        }}
        details summary:hover {{
            background-color: #ecf0f1;
        }}
        details[open] summary {{
            border-bottom-left-radius: 0;
            border-bottom-right-radius: 0;
            border-bottom: none;
        }}
        details .details-content {{
            border: 1px solid #ddd;
            border-top: none;
            border-radius: 0 0 4px 4px;
            padding: 0;
        }}
        details .details-content table {{
            margin: 0;
            border: none;
        }}
        details .details-content table td,
        details .details-content table th {{
            border-left: none;
            border-right: none;
        }}
        details .details-content table tr:first-child td {{
            border-top: none;
        }}
        details .details-content table tr:last-child td {{
            border-bottom: none;
        }}
        details .details-content pre {{
            margin: 0;
            padding: 15px;
            background-color: #f8f9fa;
            font-size: 13px;
            line-height: 1.5;
            overflow-x: auto;
            white-space: pre;
            font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace;
            color: #2c3e50;
        }}
        .plot-container {{
            margin: 30px 0;
        }}
        .metric-section {{
            margin-top: 50px;
            padding-top: 30px;
            border-top: 3px solid #e0e0e0;
        }}
        .footer {{
            margin-top: 50px;
            text-align: center;
            color: #95a5a6;
            font-size: 0.9em;
        }}
        .error {{
            background-color: #fee;
            border: 1px solid #fcc;
            border-radius: 4px;
            padding: 10px;
            margin: 10px 0;
            color: #c33;
        }}
        /* Image gallery styles */
        .iops-gallery {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
            gap: 18px;
            margin: 20px 0;
        }}
        .iops-gallery-card {{
            border: 1px solid #ddd;
            border-radius: 6px;
            padding: 12px;
            background-color: #fff;
        }}
        .iops-gallery-card h4 {{
            margin: 0 0 10px 0;
            color: #34495e;
            font-size: 0.95em;
        }}
        .iops-gallery-thumbs {{
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .iops-gallery-thumbs img {{
            max-width: 100%;
            height: auto;
            border: 1px solid #eee;
            border-radius: 4px;
            cursor: zoom-in;
        }}
        .iops-gallery-card .caption {{
            color: #7f8c8d;
            font-size: 0.82em;
            margin: 8px 0 0 0;
            word-break: break-word;
        }}
        .iops-lightbox {{
            display: none;
            position: fixed;
            inset: 0;
            background-color: rgba(0,0,0,0.85);
            z-index: 10000;
            align-items: center;
            justify-content: center;
        }}
        .iops-lightbox.active {{
            display: flex;
        }}
        .iops-lightbox img {{
            /* Fill most of the viewport while preserving aspect ratio. Using a sized
               box with object-fit (rather than only max-width/height) makes the image
               scale UP to fill the screen, so "enlarge" is always clearly larger than
               the thumbnail even when the source image is small. */
            width: 90vw;
            height: 90vh;
            object-fit: contain;
            border-radius: 4px;
            cursor: zoom-out;
        }}
        /* Version drift warning */
        .version-drift {{
            background-color: #fff8e1;
            border: 1px solid #f1c40f;
            border-radius: 4px;
            padding: 12px 15px;
            margin: 15px 0;
            color: #8a6d00;
        }}
        .version-drift strong {{
            color: #b8860b;
        }}
        td.version-mismatch {{
            background-color: #fdecea;
            font-weight: bold;
        }}
        /* Fullscreen overlay styles */
        .fullscreen-overlay {{
            display: none;
            position: fixed;
            top: 0;
            left: 0;
            width: 100vw;
            height: 100vh;
            background-color: rgba(255, 255, 255, 0.98);
            z-index: 9999;
            padding: 20px;
            box-sizing: border-box;
        }}
        .fullscreen-overlay.active {{
            display: block;
        }}
        .fullscreen-close {{
            position: absolute;
            top: 15px;
            right: 25px;
            font-size: 32px;
            cursor: pointer;
            color: #333;
            z-index: 10001;
            background: #f0f0f0;
            border: none;
            border-radius: 4px;
            padding: 5px 15px;
        }}
        .fullscreen-close:hover {{
            background: #e0e0e0;
        }}
        .fullscreen-plot {{
            width: 100%;
            height: calc(100vh - 60px);
            margin-top: 40px;
        }}
        /* Fullscreen button on plots */
        .plot-wrapper {{
            position: relative;
        }}
        .fullscreen-btn {{
            position: absolute;
            bottom: 10px;
            left: 10px;
            z-index: 100;
            background: rgba(240,240,240,0.95);
            border: 1px solid #ccc;
            border-radius: 4px;
            padding: 4px 8px;
            cursor: pointer;
            font-size: 12px;
            opacity: 0.7;
            transition: opacity 0.2s;
        }}
        .fullscreen-btn:hover {{
            background: #e0e0e0;
            opacity: 1;
        }}
    </style>
</head>
<body>
<div class="container">
    <div class="report-header">
        {logo_html}
        <h1>{benchmark_name} - Analysis Report</h1>
    </div>
    <div class="info-box">
        <p><strong>Generated:</strong> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
        <p><strong>Benchmark Run:</strong> {timestamp}</p>
        <p><strong>Description:</strong> {html_module.escape(str(self.metadata['benchmark'].get('description', 'N/A')))}</p>
        <p><strong>Total Executions:</strong> {len(self.df)}</p>
    </div>
"""

    def _gather_execution_status_counts(self) -> "Counter":
        """Count execution statuses from the run index and per-execution status files.

        Reads ``__iops_index.json`` and resolves each execution's status with the
        same logic used by ``iops find`` (the single source of truth for status).
        This is independent of the results DataFrame, which is filtered to
        SUCCEEDED rows at load time, so failed/skipped/pending executions are
        only visible here.

        Returns:
            A Counter keyed by status (SUCCEEDED, FAILED, ERROR, SKIPPED,
            RUNNING, PENDING, UNKNOWN). Empty when no index is available
            (e.g. the execution_index probe was disabled for the run).
        """
        from collections import Counter
        from iops.results.find import _read_status

        counts: Counter = Counter()
        index_path = self.workdir / "__iops_index.json"
        if not index_path.exists():
            return counts

        try:
            with open(index_path, 'r') as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return counts

        for entry in (data.get('executions') or {}).values():
            exec_path = self.workdir / entry.get('path', '')
            status_info = _read_status(exec_path)
            counts[status_info.get('status', 'UNKNOWN')] += 1

        return counts

    def _generate_summary_section(self, report_vars: List[str], metrics: List[str]) -> str:
        """Generate summary statistics section."""
        html = "<h2>Summary Statistics</h2>\n"

        # Gather all data needed for the overview
        benchmark_meta = self.metadata['benchmark']
        executor = benchmark_meta.get('executor', 'local')
        search_method = benchmark_meta.get('search_method', 'exhaustive')
        repetitions = benchmark_meta.get('repetitions', 1)
        total_rows = len(self.df)

        # Get planner stats and calculate combinations
        planner_stats = benchmark_meta.get('planner_stats') or {}
        total_search_space = planner_stats.get('total_space_size', 0)

        if 'execution.execution_id' in self.df.columns:
            combinations_tested = self.df['execution.execution_id'].nunique()
        else:
            # Approximate fallback: df only holds SUCCEEDED rows, so executions
            # with partially failed repetitions contribute fewer than
            # `repetitions` rows. Ceiling division avoids undercounting them.
            if repetitions > 0:
                combinations_tested = (total_rows + repetitions - 1) // repetitions
            else:
                combinations_tested = total_rows

        # Check for cached results
        cached_count = 0
        if 'metadata.__cached' in self.df.columns:
            cached_count = (self.df['metadata.__cached'] == True).sum()

        # ========== EXECUTION OVERVIEW (always visible) ==========
        html += "<h3>Execution Overview</h3>\n<table>\n"
        html += "<tr><th>Metric</th><th>Value</th></tr>\n"

        # Benchmark Name
        html += f"<tr><td><strong>Benchmark Name</strong></td><td>{html_module.escape(str(benchmark_meta.get('name', 'N/A')))}</td></tr>\n"

        # Search Method (with seed if applicable)
        random_seed = benchmark_meta.get('random_seed')
        if search_method in ('bayesian', 'random') and random_seed is not None:
            html += f"<tr><td><strong>Search Method</strong></td><td>{search_method} (seed: {random_seed})</td></tr>\n"
        else:
            html += f"<tr><td><strong>Search Method</strong></td><td>{search_method}</td></tr>\n"

        if total_search_space > 0:
            html += f"<tr><td><strong>Total Space</strong></td><td>{total_search_space:,} parameter combinations</td></tr>\n"

        html += f"<tr><td><strong>Total Executions</strong></td><td>{combinations_tested} × {repetitions} = {total_rows}</td></tr>\n"

        # Runtime (essential)
        runtime_str = None
        if 'total_runtime_seconds' in benchmark_meta:
            total_runtime = benchmark_meta['total_runtime_seconds']
            if total_runtime < 60:
                runtime_str = f"{total_runtime:.1f}s"
            elif total_runtime < 3600:
                runtime_str = f"{total_runtime/60:.1f}m"
            else:
                runtime_str = f"{total_runtime/3600:.2f}h"
            html += f"<tr><td><strong>Total Runtime</strong></td><td>{runtime_str}</td></tr>\n"

        # Execution status counts (from the run index + status files, since the
        # results DataFrame is filtered to SUCCEEDED rows at load time).
        status_counts = self._gather_execution_status_counts()
        total_executions = sum(status_counts.values())
        succeeded = status_counts.get('SUCCEEDED', 0)

        # Success rate in the overview when not everything succeeded.
        if total_executions > 0 and succeeded != total_executions:
            success_rate = succeeded / total_executions * 100
            html += (f"<tr><td><strong>Success Rate</strong></td>"
                     f"<td>{succeeded}/{total_executions} ({success_rate:.1f}%)</td></tr>\n")

        html += "</table>\n"

        # ========== EXECUTION STATUS (always visible when available) ==========
        if total_executions > 0:
            # Display statuses in a meaningful order, then any unexpected ones.
            status_order = ['SUCCEEDED', 'FAILED', 'ERROR', 'SKIPPED',
                            'RUNNING', 'PENDING', 'UNKNOWN']
            ordered = [s for s in status_order if status_counts.get(s)]
            ordered += [s for s in status_counts if s not in status_order]

            html += "<h3>Execution Status</h3>\n<table>\n"
            html += "<tr><th>Status</th><th>Count</th><th>Percentage</th></tr>\n"
            for status in ordered:
                count = status_counts[status]
                pct = count / total_executions * 100
                css_class = f"status-{status.lower()}"
                html += (f"<tr><td><span class=\"{css_class}\">{status}</span></td>"
                         f"<td>{count}</td><td>{pct:.1f}%</td></tr>\n")
            html += (f"<tr><td><strong>Total</strong></td>"
                     f"<td><strong>{total_executions}</strong></td><td>100.0%</td></tr>\n")
            html += "</table>\n"

        # ========== METRICS OVERVIEW (always visible) ==========
        html += "<h3>Metrics Overview</h3>\n<table>\n"
        html += "<tr><th>Metric</th><th>Min</th><th>Max</th><th>Mean</th><th>Std Dev</th></tr>\n"

        for metric in metrics:
            col = self._get_metric_column(metric)
            if col in self.df.columns:
                stats = self.df[col].describe()
                html += f"<tr><td><strong>{metric}</strong></td>"
                html += f"<td>{stats['min']:.4f}</td>"
                html += f"<td>{stats['max']:.4f}</td>"
                html += f"<td>{stats['mean']:.4f}</td>"
                html += f"<td>{stats['std']:.4f}</td></tr>\n"

        html += "</table>\n"

        # ========== COLLAPSIBLE DETAILS ==========
        html += "<details>\n<summary>Execution Details</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Metric</th><th>Value</th></tr>\n"

        # Environment details
        run_ver = getattr(self, 'run_version', 'unknown')
        report_ver = getattr(self, 'report_version', _get_iops_version())
        if run_ver != 'unknown':
            if run_ver != report_ver:
                html += f"<tr><td><strong>IOPS Version</strong></td><td>{run_ver} <em>(report: v{report_ver})</em></td></tr>\n"
            else:
                html += f"<tr><td><strong>IOPS Version</strong></td><td>{run_ver}</td></tr>\n"

        hostname = benchmark_meta.get('hostname')
        if hostname:
            html += f"<tr><td><strong>Hostname</strong></td><td>{html_module.escape(str(hostname))}</td></tr>\n"

        html += f"<tr><td><strong>Executor</strong></td><td>{executor}</td></tr>\n"

        # Detailed timing
        if 'benchmark_start_time' in benchmark_meta:
            start_time = benchmark_meta['benchmark_start_time']
            # Format ISO timestamp more readably
            if 'T' in str(start_time):
                start_time = str(start_time).replace('T', ' ').split('.')[0]
            html += f"<tr><td><strong>Start Time</strong></td><td>{start_time}</td></tr>\n"

        if 'benchmark_end_time' in benchmark_meta:
            end_time = benchmark_meta['benchmark_end_time']
            if 'T' in str(end_time):
                end_time = str(end_time).replace('T', ' ').split('.')[0]
            html += f"<tr><td><strong>End Time</strong></td><td>{end_time}</td></tr>\n"

        # Cached results
        if cached_count > 0:
            executed_count = total_rows - cached_count
            cache_rate = (cached_count / total_rows * 100) if total_rows > 0 else 0
            html += f"<tr><td><strong>Cached Results</strong></td><td>{cached_count} ({cache_rate:.1f}%)</td></tr>\n"
            html += f"<tr><td><strong>Actually Executed</strong></td><td>{executed_count}</td></tr>\n"

        # Average execution duration
        has_timing = 'metadata.__submission_time' in self.df.columns and 'metadata.__end' in self.df.columns
        if has_timing:
            execution_time, formatted_time = self._calculate_total_execution_time()
            if execution_time is not None:
                actual_executed = total_rows - cached_count if cached_count > 0 else total_rows
                if actual_executed > 0:
                    avg_duration = execution_time / actual_executed
                    if avg_duration < 60:
                        avg_duration_str = f"{avg_duration:.1f}s"
                    elif avg_duration < 3600:
                        avg_duration_str = f"{avg_duration / 60:.1f}m"
                    else:
                        avg_duration_str = f"{avg_duration / 3600:.1f}h"
                    html += f"<tr><td><strong>Avg Execution Duration</strong></td><td>{avg_duration_str}</td></tr>\n"

        # SLURM-specific timing
        has_slurm_timing = ('metadata.__job_start' in self.df.columns and
                           'metadata.__submission_time' in self.df.columns and
                           'metadata.__end' in self.df.columns)
        if executor == 'slurm' and has_slurm_timing:
            df_executed = self.df[self.df['metadata.__cached'] != True] if 'metadata.__cached' in self.df.columns else self.df

            if len(df_executed) > 0:
                submit_times = pd.to_datetime(df_executed['metadata.__submission_time'], errors='coerce')
                job_start_times = pd.to_datetime(df_executed['metadata.__job_start'], errors='coerce')
                end_times = pd.to_datetime(df_executed['metadata.__end'], errors='coerce')

                wait_times = (job_start_times - submit_times).dt.total_seconds()
                valid_wait = wait_times[~wait_times.isna()]

                if len(valid_wait) > 0:
                    avg_wait = valid_wait.mean()
                    if avg_wait < 60:
                        wait_str = f"{avg_wait:.1f}s"
                    elif avg_wait < 3600:
                        wait_str = f"{avg_wait/60:.1f}m"
                    else:
                        wait_str = f"{avg_wait/3600:.2f}h"
                    html += f"<tr><td><strong>Avg Queue Wait</strong></td><td>{wait_str}</td></tr>\n"

        # Core-hours
        cores_expr = self.metadata['benchmark'].get('cores_expr')
        if cores_expr:
            total_core_hours = self._calculate_total_core_hours()
            if total_core_hours is not None:
                html += f"<tr><td><strong>Total Core-Hours</strong></td><td>{total_core_hours:.2f}</td></tr>\n"

            avg_cores = self._calculate_average_cores()
            if avg_cores is not None:
                html += f"<tr><td><strong>Avg Cores per Execution</strong></td><td>{avg_cores:.1f}</td></tr>\n"

        html += "</table>\n</div>\n</details>\n"

        # Search Space (collapsible) - show ALL swept variables including strings
        html += "<details>\n<summary>Search Space</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Variable</th><th>Type</th><th>Values</th></tr>\n"

        all_swept_vars = self._get_swept_vars()
        for var in all_swept_vars:
            col = self._get_var_column(var)
            var_info = self.metadata['variables'].get(var, {})
            var_type = var_info.get('type', 'unknown')
            if col in self.df.columns:
                unique_values = self.df[col].unique()
                # Sort if possible (strings and numbers)
                try:
                    unique_values = sorted(unique_values)
                except TypeError:
                    pass  # Mixed types, keep original order
                values_str = ", ".join(html_module.escape(str(v)) for v in unique_values)
            else:
                values_str = "N/A"
            html += (f"<tr><td><strong>{html_module.escape(str(var))}</strong></td>"
                     f"<td>{html_module.escape(str(var_type))}</td><td>{values_str}</td></tr>\n")

        html += "</table>\n</div>\n</details>\n"

        return html

    def _generate_system_environment_section(self) -> str:
        """
        Generate System Environment section showing compute node information.

        Displays information collected from compute nodes by the system probe:
        - Node hostnames
        - CPU model and core counts
        - Memory
        - Operating system
        - Parallel filesystems (Lustre, GPFS, BeeGFS, etc.)
        - InfiniBand/interconnect devices

        Returns:
            HTML string for the system environment section, or empty string if no data
        """
        sys_env = self.metadata.get('system_environment', {})
        if not sys_env:
            return ""

        html = "<h2>System Environment</h2>\n"
        html += "<p>Information collected from compute nodes during benchmark execution:</p>\n"

        # Summary table (collapsible)
        html += "<details>\n<summary>Hardware Summary</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Property</th><th>Value</th></tr>\n"

        # Node count
        node_count = sys_env.get('node_count', 0)
        nodes = sys_env.get('nodes', [])
        # Escape probe-derived node names; markup built below is intentional.
        escaped_nodes = ', '.join(html_module.escape(str(n)) for n in nodes)
        if node_count > 0:
            if node_count <= 5:
                nodes_str = escaped_nodes
            else:
                # Use expandable details element for long node lists
                nodes_str = (
                    f"<details><summary>{node_count} nodes (click to expand)</summary>"
                    f"<div style='margin-top: 5px;'>{escaped_nodes}</div></details>"
                )
            html += f"<tr><td><strong>Compute Nodes</strong></td><td>{nodes_str}</td></tr>\n"

        # CPU info
        cpu_model = sys_env.get('cpu_model')
        if cpu_model:
            if isinstance(cpu_model, list):
                cpu_model = ', '.join(str(m) for m in cpu_model)
            html += f"<tr><td><strong>CPU Model</strong></td><td>{html_module.escape(str(cpu_model))}</td></tr>\n"

        cpu_cores = sys_env.get('cpu_cores_per_node')
        if cpu_cores:
            html += f"<tr><td><strong>CPU Cores/Node</strong></td><td>{html_module.escape(str(cpu_cores))}</td></tr>\n"

        # Memory
        memory = sys_env.get('memory_gb_per_node')
        if memory:
            html += f"<tr><td><strong>Memory/Node</strong></td><td>{html_module.escape(str(memory))} GB</td></tr>\n"

        # OS and Kernel
        os_name = sys_env.get('os')
        if os_name:
            if isinstance(os_name, list):
                os_name = ', '.join(str(o) for o in os_name)
            html += f"<tr><td><strong>Operating System</strong></td><td>{html_module.escape(str(os_name))}</td></tr>\n"

        kernel = sys_env.get('kernel')
        if kernel:
            if isinstance(kernel, list):
                kernel = ', '.join(str(k) for k in kernel)
            html += f"<tr><td><strong>Kernel</strong></td><td>{html_module.escape(str(kernel))}</td></tr>\n"

        html += "</table>\n</div>\n</details>\n"

        # Parallel Filesystems (collapsible)
        filesystems = sys_env.get('filesystems', [])
        if filesystems:
            html += "<details>\n<summary>Parallel Filesystems</summary>\n"
            html += '<div class="details-content">\n<table>\n'
            html += "<tr><th>Type</th><th>Mount Point</th></tr>\n"
            for fs in filesystems:
                if ':' in fs:
                    fs_type, mount = fs.split(':', 1)
                    html += (f"<tr><td>{html_module.escape(fs_type)}</td>"
                             f"<td>{html_module.escape(mount)}</td></tr>\n")
            html += "</table>\n</div>\n</details>\n"

        # Interconnect
        interconnect = sys_env.get('interconnect', [])
        if interconnect:
            html += "<h3>Interconnect</h3>\n"
            html += ("<p><strong>InfiniBand Devices:</strong> "
                     f"{', '.join(html_module.escape(str(dev)) for dev in interconnect)}</p>\n")

        return html

    # Image formats supported by the gallery (suffix -> MIME type).
    _IMAGE_MIME = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".svg": "image/svg+xml",
    }
    # Raster formats Pillow can downscale.
    _RASTER_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
    # Skip embedding files larger than this (raw bytes) to keep reports sane.
    _MAX_IMAGE_BYTES = 25 * 1024 * 1024
    _VERSIONS_FILENAME = "__iops_versions.json"

    def _iter_executions(self) -> List[tuple]:
        """
        Yield (exec_key, exec_dir, params) for each execution in __iops_index.json.

        exec_dir is an absolute Path to the exec_XXXX folder; params is the dict of
        swept variable values recorded for that execution. Returns [] when no index
        is available (e.g. execution_index probe disabled).
        """
        index_path = self.workdir / "__iops_index.json"
        if not index_path.exists():
            return []
        try:
            with open(index_path, "r") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return []

        executions = []
        for exec_key, entry in (data.get("executions") or {}).items():
            rel_path = entry.get("path")
            if not rel_path:
                continue
            executions.append((exec_key, self.workdir / rel_path, entry.get("params") or {}))
        executions.sort(key=lambda t: (self._execution_id_to_int(t[0]) or 0, t[0]))
        return executions

    def _execution_search_dirs(self, exec_dir: Path) -> List[Path]:
        """Return the exec folder plus its repetition_* subfolders (where probes write)."""
        dirs = [exec_dir]
        if exec_dir.is_dir():
            dirs.extend(sorted(p for p in exec_dir.glob("repetition_*") if p.is_dir()))
        return dirs

    def _render_gallery_source(self, source: str, params: Dict[str, Any], exec_dir: Path) -> str:
        """Render an explicit gallery source template with this execution's context."""
        try:
            return Template(source).render(execution_dir=str(exec_dir), **params)
        except Exception:
            return source

    def _collect_execution_images(self, exec_dir: Path, gallery, params: Dict[str, Any]) -> List[Path]:
        """Collect image files for one execution from the convention folder and explicit sources."""
        found: List[Path] = []
        search_dirs = self._execution_search_dirs(exec_dir)

        # 1. Convention folder (auto-discovered) inside the exec/repetition dirs.
        for base in search_dirs:
            folder = base / gallery.folder
            if folder.is_dir():
                found.extend(sorted(folder.glob(gallery.pattern)))

        # 2. Explicit templated sources, resolved per execution. Absolute paths are
        #    used as-is; relative paths are resolved against the exec/repetition dirs.
        #    Glob characters in the resolved path are honored.
        for source in (gallery.sources or []):
            rendered = self._render_gallery_source(source, params, exec_dir).strip()
            if not rendered:
                continue
            candidate = Path(rendered)
            if candidate.is_absolute():
                parent, name = candidate.parent, candidate.name
                found.extend(sorted(parent.glob(name)) if any(c in name for c in "*?[") else
                             ([candidate] if candidate.is_file() else []))
            else:
                for base in search_dirs:
                    found.extend(sorted(base.glob(rendered)))

        # Deduplicate by resolved path, preserve order, keep only real files.
        seen, unique = set(), []
        for path in found:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved not in seen and path.is_file():
                seen.add(resolved)
                unique.append(path)
        return unique

    def _maybe_downscale_image(self, data: bytes, max_width: Optional[int], suffix: str, mime: str) -> tuple:
        """Downscale a raster image to max_width if Pillow is available; return (bytes, mime)."""
        if not max_width or suffix not in self._RASTER_SUFFIXES:
            return data, mime
        try:
            import io
            from PIL import Image
        except ImportError:
            if not getattr(self, "_pillow_warned", False):
                logging.getLogger(__name__).warning(
                    "reporting.gallery.max_width is set but Pillow is not installed; "
                    "embedding images at full size. Install 'pillow' to enable downscaling."
                )
                self._pillow_warned = True
            return data, mime
        try:
            img = Image.open(io.BytesIO(data))
            if img.width <= max_width:
                return data, mime
            new_height = max(1, round(img.height * (max_width / float(img.width))))
            img = img.resize((max_width, new_height), Image.LANCZOS)
            out_fmt = "JPEG" if suffix in {".jpg", ".jpeg"} else "PNG"
            if out_fmt == "JPEG" and img.mode in ("RGBA", "P", "LA"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format=out_fmt)
            return buf.getvalue(), ("image/jpeg" if out_fmt == "JPEG" else "image/png")
        except Exception:
            return data, mime

    def _image_to_data_uri(self, path: Path, max_width: Optional[int]) -> Optional[str]:
        """Read an image, optionally downscale, and return a base64 data URI (or None)."""
        suffix = path.suffix.lower()
        mime = self._IMAGE_MIME.get(suffix)
        if mime is None:
            return None
        try:
            if path.stat().st_size > self._MAX_IMAGE_BYTES:
                logging.getLogger(__name__).warning(
                    "Skipping gallery image %s: exceeds %d MB.", path, self._MAX_IMAGE_BYTES // (1024 * 1024)
                )
                return None
            data = path.read_bytes()
        except OSError:
            return None
        data, mime = self._maybe_downscale_image(data, max_width, suffix, mime)
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    def _generate_gallery_section(self, report_vars: List[str]) -> str:
        """
        Generate the per-execution image gallery section.

        Embeds images discovered per execution (convention folder + explicit sources)
        as a thumbnail grid, grouped by execution, with selected parameters as captions.
        Returns an empty string when disabled or when no images are found.
        """
        gallery = getattr(self.report_config, "gallery", None)
        if not gallery or not gallery.enabled:
            return ""
        if self.report_config.sections and not self.report_config.sections.gallery:
            return ""

        caption_vars = gallery.caption_vars if gallery.caption_vars is not None else report_vars

        cards = []
        for exec_key, exec_dir, params in self._iter_executions():
            images = self._collect_execution_images(exec_dir, gallery, params)
            if not images:
                continue
            thumbs = []
            for img_path in images:
                data_uri = self._image_to_data_uri(img_path, gallery.max_width)
                if data_uri is None:
                    continue
                alt = html_module.escape(img_path.name)
                thumbs.append(
                    f'<img src="{data_uri}" alt="{alt}" title="{alt}" '
                    f'onclick="iopsLightbox(this.src)">'
                )
            if not thumbs:
                continue

            caption_bits = [
                f"{html_module.escape(str(v))}={html_module.escape(str(params[v]))}"
                for v in caption_vars if v in params
            ]
            caption_html = (
                f'<p class="caption">{", ".join(caption_bits)}</p>' if caption_bits else ""
            )
            cards.append(
                f'<div class="iops-gallery-card">\n'
                f"  <h4>{html_module.escape(exec_key)}</h4>\n"
                f'  <div class="iops-gallery-thumbs">{"".join(thumbs)}</div>\n'
                f"  {caption_html}\n"
                f"</div>"
            )

        if not cards:
            return ""

        title = html_module.escape(gallery.title or "Image Gallery")
        html = f"<h2>{title}</h2>\n"
        html += (
            "<p>Per-test images collected from each execution. "
            "Click a thumbnail to enlarge.</p>\n"
        )
        html += f'<div class="iops-gallery">\n{chr(10).join(cards)}\n</div>\n'
        # Shared lightbox overlay + handler (rendered once with the gallery).
        html += (
            '<div id="iops-lightbox" class="iops-lightbox" '
            "onclick=\"this.classList.remove('active')\">"
            '<img id="iops-lightbox-img" src="" alt="enlarged image"></div>\n'
            "<script>\n"
            "function iopsLightbox(src) {\n"
            "  var lb = document.getElementById('iops-lightbox');\n"
            "  document.getElementById('iops-lightbox-img').src = src;\n"
            "  lb.classList.add('active');\n"
            "}\n"
            "</script>\n"
        )
        return html

    def _load_execution_versions(self) -> List[tuple]:
        """
        Load captured software versions per execution.

        Returns a list of (exec_key, params, versions_dict) for executions that have a
        __iops_versions.json (written by the version probe). Reads the first such file
        found in the exec folder or its repetition subfolders.
        """
        results = []
        for exec_key, exec_dir, params in self._iter_executions():
            versions = None
            for base in self._execution_search_dirs(exec_dir):
                vpath = base / self._VERSIONS_FILENAME
                if vpath.is_file():
                    try:
                        with open(vpath, "r") as f:
                            versions = json.load(f)
                        break
                    except (json.JSONDecodeError, OSError):
                        continue
            if versions:
                results.append((exec_key, params, versions))
        return results

    def _generate_versions_section(self) -> str:
        """
        Generate the software versions section with a cross-execution drift warning.

        Renders a table of captured versions per execution. When a component reports
        more than one distinct value across executions, a prominent warning is shown
        (this is the cache-mixing detector: results produced by different software
        versions sitting in the same study).
        """
        if self.report_config.sections and not self.report_config.sections.versions:
            return ""

        records = self._load_execution_versions()
        if not records:
            return ""

        # Stable, first-seen ordering of components across all executions.
        components = []
        for _, _, versions in records:
            for name in versions:
                if name not in components:
                    components.append(name)
        if not components:
            return ""

        # Detect drift: a component with >1 distinct value across executions.
        modal_value = {}
        drifted = []
        for component in components:
            values = [v.get(component, "") for _, _, v in records]
            distinct = {val for val in values}
            # Most common value (used to highlight the outliers).
            modal_value[component] = max(distinct, key=lambda val: values.count(val))
            if len(distinct) > 1:
                drifted.append((component, sorted(distinct)))

        html = "<h2>Software Versions</h2>\n"

        if drifted:
            warn_items = "".join(
                f"<li><strong>{html_module.escape(comp)}</strong>: "
                f"{', '.join(html_module.escape(str(v)) for v in vals if v)}"
                + (" <em>(some executions reported no version)</em>"
                   if any(not v for v in vals) else "")
                + "</li>"
                for comp, vals in drifted
            )
            html += (
                '<div class="version-drift">\n'
                "<strong>Warning: software version drift detected.</strong>\n"
                "<p>The following components differ across executions. Results produced "
                "by different versions may not be comparable (this often happens when a "
                "study mixes freshly executed tests with older cached results):</p>\n"
                f"<ul>{warn_items}</ul>\n"
                "</div>\n"
            )

        # Versions table: one row per execution, one column per component.
        html += "<details open>\n<summary>Versions per execution</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Execution</th>"
        for component in components:
            html += f"<th>{html_module.escape(component)}</th>"
        html += "</tr>\n"

        for exec_key, _, versions in records:
            html += f"<tr><td><strong>{html_module.escape(exec_key)}</strong></td>"
            for component in components:
                value = versions.get(component, "")
                display = html_module.escape(str(value)) if value else "<em>n/a</em>"
                cell_class = ""
                if len(records) > 1 and value != modal_value.get(component, value):
                    cell_class = ' class="version-mismatch"'
                html += f"<td{cell_class}>{display}</td>"
            html += "</tr>\n"

        html += "</table>\n</div>\n</details>\n"
        return html

    def _generate_best_configs_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """Generate best configurations section."""
        top_n = self.report_config.best_results.top_n
        min_samples = self.report_config.best_results.min_samples

        html = "<h2>Best Configurations</h2>\n"
        html += f"<p>Top {top_n} configurations for each metric"
        if min_samples > 1:
            html += f" (minimum {min_samples} samples required)"
        html += ":</p>\n"

        var_cols = [self._get_var_column(v) for v in report_vars]

        for metric in metrics:
            metric_col = self._get_metric_column(metric)
            if metric_col not in self.df.columns:
                continue

            # Group by parameter combination and get mean. Use sentinel names
            # for the stat columns so they cannot collide with a user variable
            # named "mean", "std", or "count" (which would create duplicate
            # column labels and break boolean indexing).
            mean_col, std_col, count_col = "__stat_mean", "__stat_std", "__stat_count"
            group_cols = var_cols
            df_grouped = self.df.groupby(group_cols)[metric_col].agg(['mean', 'std', 'count']).reset_index()
            df_grouped.columns = report_vars + [mean_col, std_col, count_col]

            # Filter by minimum samples
            df_filtered = df_grouped[df_grouped[count_col] >= min_samples]

            if len(df_filtered) == 0:
                html += f"<details>\n<summary>Best for {metric}</summary>\n"
                html += f'<div class="details-content"><p><em>No configurations with at least {min_samples} samples found.</em></p></div>\n</details>\n'
                continue

            # Sort by mean (descending for most metrics, ascending for latency/time)
            ascending = 'latency' in metric.lower() or 'time' in metric.lower()
            df_top = df_filtered.sort_values(mean_col, ascending=ascending).head(top_n)

            html += f"<details>\n<summary>Best for {metric}</summary>\n"
            html += '<div class="details-content">\n<table>\n<tr><th>Rank</th>'
            for var in report_vars:
                html += f"<th>{var}</th>"
            html += f"<th>{metric} (mean)</th><th>Std Dev</th><th>Samples</th></tr>\n"

            for idx, (i, row) in enumerate(df_top.iterrows(), 1):
                # Find the executions matching this parameter combination.
                mask = True
                for report_var in report_vars:
                    col = self._get_var_column(report_var)
                    mask = mask & (self.df[col] == row[report_var])
                matching_rows = self.df[mask]

                rendered_command = None

                # Prefer the exact command recorded for this execution in the
                # index. It captures runtime-only references such as
                # {{ inputs.<name>.path }} that cannot be reconstructed from the
                # swept variables alone.
                if len(matching_rows) > 0 and 'execution.execution_id' in self.df.columns:
                    rendered_command = self._command_for_execution_id(
                        matching_rows.iloc[0]['execution.execution_id']
                    )

                # Fall back to re-rendering the command template from the
                # variable values (used when no index is available).
                if rendered_command is None:
                    var_values = {}
                    for var_name in self.metadata['variables'].keys():
                        var_col = self._get_var_column(var_name)
                        if var_col in self.df.columns and len(matching_rows) > 0:
                            var_values[var_name] = matching_rows.iloc[0][var_col]
                    rendered_command = self._render_command(var_values)

                rendered_command = html_module.escape(str(rendered_command))

                html += f"<tr><td rowspan='2'>{idx}</td>"
                for var in report_vars:
                    html += f"<td>{html_module.escape(str(row[var]))}</td>"
                html += f"<td><strong>{row[mean_col]:.4f}</strong></td>"
                html += f"<td>{row[std_col]:.4f}</td>"
                html += f"<td>{int(row[count_col])}</td></tr>\n"

                # Add command row
                html += f"<tr><td colspan='{len(report_vars) + 3}' style='background-color: #f0f0f0; font-family: monospace; font-size: 0.9em; padding: 8px;'>"
                html += f"<strong>Command:</strong> {rendered_command}</td></tr>\n"

            html += "</table>\n</div>\n</details>\n"

        return html

    def _generate_bayesian_optimization_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """Generate Bayesian optimization search evolution section."""
        html = "<h2>Bayesian Optimization Search Evolution</h2>\n"
        html += "<p>These plots show how the Bayesian optimization algorithm explored the parameter space "
        html += "and converged towards optimal configurations over successive iterations.</p>\n"

        # Get target metric from bayesian_config (support both old and new field names)
        bayesian_config = self.metadata['benchmark'].get('bayesian_config', {})
        target_metric = bayesian_config.get('objective_metric') or bayesian_config.get('target_metric')
        objective = bayesian_config.get('objective', 'minimize')
        n_initial_points = bayesian_config.get('n_initial_points', 5)
        n_iterations = bayesian_config.get('n_iterations', 20)
        acquisition_func = bayesian_config.get('acquisition_func', 'EI')
        base_estimator = bayesian_config.get('base_estimator', 'RF')
        xi = bayesian_config.get('xi', 0.01)
        kappa = bayesian_config.get('kappa', 1.96)

        if not target_metric:
            html += "<p><em>Warning: objective_metric not found in bayesian_config</em></p>\n"
            return html

        # Ensure we have execution_id for ordering
        if 'execution.execution_id' not in self.df.columns:
            html += "<p><em>Warning: execution_id not found in results</em></p>\n"
            return html

        # Get planner stats for search space info
        planner_stats = self.metadata['benchmark'].get('planner_stats') or {}
        total_space_size = planner_stats.get('total_space_size', 0)

        # Display Bayesian optimization configuration (collapsible)
        html += "<details>\n<summary>Optimization Configuration</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Parameter</th><th>Value</th></tr>\n"
        html += f"<tr><td><strong>Objective Metric</strong></td><td>{target_metric} ({objective})</td></tr>\n"
        html += f"<tr><td><strong>Max Iterations</strong></td><td>{n_iterations}</td></tr>\n"
        html += f"<tr><td><strong>Initial Random Points</strong></td><td>{n_initial_points}</td></tr>\n"
        html += f"<tr><td><strong>Acquisition Function</strong></td><td>{acquisition_func}</td></tr>\n"
        html += f"<tr><td><strong>Surrogate Model</strong></td><td>{base_estimator}</td></tr>\n"
        if acquisition_func in ('EI', 'PI'):
            html += f"<tr><td><strong>Xi (exploration)</strong></td><td>{xi}</td></tr>\n"
        if acquisition_func == 'LCB':
            html += f"<tr><td><strong>Kappa (exploration)</strong></td><td>{kappa}</td></tr>\n"
        html += "</table>\n</div>\n</details>\n"

        # Display search space statistics if available (collapsible)
        if total_space_size > 0:
            # Use actual number of combinations tested from dataframe, not configured n_iterations
            # (may differ due to early stopping, convergence, etc.)
            actual_combinations_tested = self.df['execution.execution_id'].nunique()
            coverage_pct = (actual_combinations_tested / total_space_size) * 100
            savings_pct = 100 - coverage_pct
            combinations_saved = total_space_size - actual_combinations_tested

            html += "<details>\n<summary>Search Space Efficiency</summary>\n"
            html += '<div class="details-content">\n<table>\n'
            html += "<tr><th>Metric</th><th>Value</th></tr>\n"
            html += f"<tr><td><strong>Total Search Space</strong></td><td>{total_space_size:,} parameter combinations</td></tr>\n"
            html += f"<tr><td><strong>Combinations Tested</strong></td><td>{actual_combinations_tested:,} ({coverage_pct:.1f}% of space)</td></tr>\n"
            html += f"<tr><td><strong>Combinations Saved</strong></td><td>{combinations_saved:,} ({savings_pct:.1f}% reduction vs exhaustive)</td></tr>\n"
            html += "</table>\n</div>\n</details>\n"

        # Create plots
        # 1. Metric evolution over iterations
        html += "<h3>Metric Evolution</h3>\n"
        html += "<p>Shows how the target metric evolved as the algorithm explored different configurations. "
        html += "The best value found so far is highlighted.</p>\n"
        fig_metric_evolution = self._create_bayesian_metric_evolution_plot(
            target_metric, objective, n_initial_points, report_vars
        )
        html += f"<div>{self._fig_to_html(fig_metric_evolution, div_id='bayesian_metric_evolution', plot_name=f'bayesian_{target_metric}_evolution')}</div>\n"

        # 2. Parameter evolution over iterations (optional, disabled by default)
        if self.report_config.sections.bayesian_parameter_evolution:
            html += "<h3>Parameter Evolution</h3>\n"
            html += "<p>Shows which parameter values were explored at each iteration. "
            html += "Colors indicate the metric value achieved.</p>\n"
            fig_param_evolution = self._create_bayesian_parameter_evolution_plot(
                report_vars, target_metric, objective, n_initial_points
            )
            html += f"<div>{self._fig_to_html(fig_param_evolution, div_id='bayesian_param_evolution', plot_name='bayesian_parameter_evolution')}</div>\n"

        return html

    def _generate_random_search_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """Generate random search exploration section."""
        html = "<h2>Random Search Exploration</h2>\n"
        html += "<p>This section shows the exploration behavior of the random search. "
        html += "Since random sampling has no optimization objective, both running maximum and minimum "
        html += "are displayed. Compare with Bayesian optimization to assess exploration efficiency.</p>\n"

        # Generate evolution plot for each metric
        for metric in metrics:
            html += f"<h3>{metric} Evolution</h3>\n"
            html += "<p>Shows metric values in execution order. Running max and min lines help visualize "
            html += "the range of values discovered over time.</p>\n"

            try:
                fig = self._create_random_metric_evolution_plot(metric, report_vars)
                html += f"<div>{self._fig_to_html(fig, div_id=f'random_evolution_{metric}', plot_name=f'random_{metric}_evolution')}</div>\n"
            except Exception as e:
                html += f'<p class="error">Error generating evolution plot for {metric}: {str(e)}</p>\n'

        return html

    def _create_random_metric_evolution_plot(self, metric: str, report_vars: List[str]) -> go.Figure:
        """
        Create plot showing metric evolution over random search iterations.

        Shows:
        - Observed metric values at each iteration
        - Running maximum (cumulative max)
        - Running minimum (cumulative min)
        - Variable values on hover

        This allows comparison with Bayesian optimization to assess exploration behavior.
        """
        metric_col = self._get_metric_column(metric)

        # Get variable columns
        var_cols = []
        for var in report_vars:
            col = self._get_var_column(var)
            if col in self.df.columns:
                var_cols.append((var, col))

        # Build aggregation dict - metric mean and first value for each variable
        agg_dict = {metric_col: 'mean'}
        for var_name, col in var_cols:
            agg_dict[col] = 'first'  # Variables are same for all reps of same execution

        # Group by execution_id and compute mean across repetitions
        df_grouped = self.df.groupby('execution.execution_id').agg(agg_dict).reset_index()
        df_grouped = df_grouped.sort_values('execution.execution_id')

        # Use normalized iteration numbers (1, 2, 3, ...) since execution IDs may have gaps
        execution_ids = self._to_python_list(df_grouped['execution.execution_id'].values)
        iterations = list(range(1, len(df_grouped) + 1))
        metric_values = self._to_python_list(df_grouped[metric_col].values)

        # Build hover text with variable values (include actual execution ID)
        hover_texts = []
        for i, (idx, row) in enumerate(df_grouped.iterrows()):
            hover_parts = [f"Iteration: {iterations[i]} (exec_id: {int(row['execution.execution_id'])})"]
            hover_parts.append(f"{metric}: {row[metric_col]:.4f}")
            hover_parts.append("")  # Empty line separator
            for var_name, col in var_cols:
                hover_parts.append(f"{var_name}: {row[col]}")
            hover_texts.append("<br>".join(hover_parts))

        # Compute running max and min
        running_max = self._to_python_list(pd.Series(metric_values).cummax().values)
        running_min = self._to_python_list(pd.Series(metric_values).cummin().values)

        # Create figure
        fig = go.Figure()

        # Observed values
        fig.add_trace(go.Scatter(
            x=iterations,
            y=metric_values,
            mode='markers+lines',
            name='Observed',
            marker=dict(size=10, color='#3498db', line=dict(width=1, color='white')),
            line=dict(color='lightgray', width=1),
            hovertemplate='%{text}<extra></extra>',
            text=hover_texts
        ))

        # Running maximum
        fig.add_trace(go.Scatter(
            x=iterations,
            y=running_max,
            mode='lines',
            name='Max so far',
            line=dict(color='#e74c3c', width=2, dash='dash'),
            hovertemplate='Iteration %{x}<br>Max: %{y:.4f}<extra></extra>'
        ))

        # Running minimum
        fig.add_trace(go.Scatter(
            x=iterations,
            y=running_min,
            mode='lines',
            name='Min so far',
            line=dict(color='#2ecc71', width=2, dash='dash'),
            hovertemplate='Iteration %{x}<br>Min: %{y:.4f}<extra></extra>'
        ))

        fig.update_layout(
            title=f'{metric} Evolution Over Random Iterations',
            xaxis_title='Iteration',
            yaxis_title=metric,
            hovermode='closest',
            template='plotly_white',
            showlegend=True,
            legend=dict(x=0.02, y=0.98, bgcolor='rgba(255,255,255,0.8)')
        )

        return fig

    def _generate_exhaustive_search_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """Generate exhaustive search exploration section."""
        html = "<h2>Exhaustive Search Exploration</h2>\n"
        html += "<p>This section shows the exploration behavior of the exhaustive search. "
        html += "All parameter combinations are tested systematically. Running maximum and minimum "
        html += "lines show the range of values discovered over execution order.</p>\n"

        # Generate evolution plot for each metric
        for metric in metrics:
            html += f"<h3>{metric} Evolution</h3>\n"
            html += "<p>Shows metric values in execution order. Running max and min lines help visualize "
            html += "the range of values discovered over time.</p>\n"

            try:
                fig = self._create_exhaustive_metric_evolution_plot(metric, report_vars)
                html += f"<div>{self._fig_to_html(fig, div_id=f'exhaustive_evolution_{metric}', plot_name=f'exhaustive_{metric}_evolution')}</div>\n"
            except Exception as e:
                html += f'<p class="error">Error generating evolution plot for {metric}: {str(e)}</p>\n'

        return html

    def _create_exhaustive_metric_evolution_plot(self, metric: str, report_vars: List[str]) -> go.Figure:
        """
        Create plot showing metric evolution over exhaustive search iterations.

        Shows:
        - Observed metric values at each iteration
        - Running maximum (cumulative max)
        - Running minimum (cumulative min)
        - Variable values on hover

        This allows comparison with other search methods.
        """
        metric_col = self._get_metric_column(metric)

        # Get variable columns
        var_cols = []
        for var in report_vars:
            col = self._get_var_column(var)
            if col in self.df.columns:
                var_cols.append((var, col))

        # Build aggregation dict - metric mean and first value for each variable
        agg_dict = {metric_col: 'mean'}
        for var_name, col in var_cols:
            agg_dict[col] = 'first'  # Variables are same for all reps of same execution

        # Group by execution_id and compute mean across repetitions
        df_grouped = self.df.groupby('execution.execution_id').agg(agg_dict).reset_index()
        df_grouped = df_grouped.sort_values('execution.execution_id')

        # Use normalized execution numbers (1, 2, 3, ...) for consistent x-axis
        execution_ids = self._to_python_list(df_grouped['execution.execution_id'].values)
        iterations = list(range(1, len(df_grouped) + 1))
        metric_values = self._to_python_list(df_grouped[metric_col].values)

        # Build hover text with variable values (include actual execution ID)
        hover_texts = []
        for i, (idx, row) in enumerate(df_grouped.iterrows()):
            hover_parts = [f"Execution: {iterations[i]} (exec_id: {int(row['execution.execution_id'])})"]
            hover_parts.append(f"{metric}: {row[metric_col]:.4f}")
            hover_parts.append("")  # Empty line separator
            for var_name, col in var_cols:
                hover_parts.append(f"{var_name}: {row[col]}")
            hover_texts.append("<br>".join(hover_parts))

        # Compute running max and min
        running_max = self._to_python_list(pd.Series(metric_values).cummax().values)
        running_min = self._to_python_list(pd.Series(metric_values).cummin().values)

        # Create figure
        fig = go.Figure()

        # Observed values
        fig.add_trace(go.Scatter(
            x=iterations,
            y=metric_values,
            mode='markers+lines',
            name='Observed',
            marker=dict(size=10, color='#9b59b6', line=dict(width=1, color='white')),
            line=dict(color='lightgray', width=1),
            hovertemplate='%{text}<extra></extra>',
            text=hover_texts
        ))

        # Running maximum
        fig.add_trace(go.Scatter(
            x=iterations,
            y=running_max,
            mode='lines',
            name='Max so far',
            line=dict(color='#e74c3c', width=2, dash='dash'),
            hovertemplate='Execution %{x}<br>Max: %{y:.4f}<extra></extra>'
        ))

        # Running minimum
        fig.add_trace(go.Scatter(
            x=iterations,
            y=running_min,
            mode='lines',
            name='Min so far',
            line=dict(color='#2ecc71', width=2, dash='dash'),
            hovertemplate='Execution %{x}<br>Min: %{y:.4f}<extra></extra>'
        ))

        fig.update_layout(
            title=f'{metric} Evolution Over Exhaustive Search',
            xaxis_title='Execution',
            yaxis_title=metric,
            hovermode='closest',
            template='plotly_white',
            showlegend=True,
            legend=dict(x=0.02, y=0.98, bgcolor='rgba(255,255,255,0.8)')
        )

        return fig

    def _generate_adaptive_probing_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """Generate adaptive probing results section."""
        adaptive_results = self.metadata.get('adaptive_results', {})
        if not adaptive_results:
            return "<h2>Adaptive Probing Results</h2>\n<p><em>No adaptive results found in metadata.</em></p>\n"

        html = "<h2>Adaptive Probing Results</h2>\n"

        # Find adaptive variable(s) from metadata
        adaptive_vars = {}
        for var_name, var_info in self.metadata['variables'].items():
            if var_info.get('adaptive') and var_info['adaptive'] is not False:
                adaptive_vars[var_name] = var_info['adaptive']

        if not adaptive_vars:
            html += "<p><em>No adaptive variable configuration found.</em></p>\n"
            return html

        escalate_var = self._get_escalate_var()
        escalate_values = self._get_escalate_values()

        for adaptive_var, adaptive_config in adaptive_vars.items():
            probe_results = adaptive_results.get(adaptive_var, {})
            is_staircase = bool(escalate_var) and any(
                _probe_frontier(p) for p in probe_results.values()
            )

            if is_staircase:
                html += (
                    f"<p>Shows the results of a staircase search over "
                    f"<strong>{adaptive_var}</strong> and <strong>{escalate_var}</strong>. "
                    f"{adaptive_var} advances while the stop condition stays false; when it "
                    f"triggers, {escalate_var} moves to its next value and the same "
                    f"{adaptive_var} is retested. The search ends when the "
                    f"{escalate_var} values run out, so the result is a frontier rather "
                    f"than a single threshold.</p>\n"
                )
            else:
                html += f"<p>Shows the results of adaptive probing for <strong>{adaptive_var}</strong>. "
                html += "Each swept variable combination gets an independent probe that advances the "
                html += "adaptive value until the stop condition is met.</p>\n"

            # Probing configuration (collapsible)
            html += "<details>\n<summary>Probing Configuration</summary>\n"
            html += '<div class="details-content">\n<table>\n'
            html += "<tr><th>Parameter</th><th>Value</th></tr>\n"
            html += f"<tr><td><strong>Variable</strong></td><td>{adaptive_var}</td></tr>\n"
            html += f"<tr><td><strong>Initial Value</strong></td><td>{adaptive_config.get('initial', 'N/A')}</td></tr>\n"
            html += f"<tr><td><strong>Direction</strong></td><td>{adaptive_config.get('direction', 'ascending')}</td></tr>\n"

            # Step method
            if 'factor' in adaptive_config:
                html += f"<tr><td><strong>Step Method</strong></td><td>Multiply by {adaptive_config['factor']}</td></tr>\n"
            elif 'increment' in adaptive_config:
                html += f"<tr><td><strong>Step Method</strong></td><td>Increment by {adaptive_config['increment']}</td></tr>\n"
            elif 'step_expr' in adaptive_config:
                html += f"<tr><td><strong>Step Method</strong></td><td>Expression: <code>{adaptive_config['step_expr']}</code></td></tr>\n"

            html += f"<tr><td><strong>Stop Condition</strong></td><td><code>{adaptive_config.get('stop_when', 'N/A')}</code></td></tr>\n"
            html += f"<tr><td><strong>Max Iterations</strong></td><td>{adaptive_config.get('max_iterations', 'N/A')}</td></tr>\n"
            if is_staircase:
                values_str = ", ".join(html_module.escape(str(v)) for v in escalate_values)
                html += f"<tr><td><strong>Escalating Variable</strong></td><td>{escalate_var}</td></tr>\n"
                html += f"<tr><td><strong>Escalation Values</strong></td><td>{values_str}</td></tr>\n"
            html += "</table>\n</div>\n</details>\n"

            # Frontier: for a staircase this is the result, so lead with it
            if is_staircase:
                html += self._render_frontier_table(
                    adaptive_var, escalate_var, probe_results
                )
                try:
                    fig = self._create_staircase_plot(
                        adaptive_var, escalate_var, probe_results
                    )
                    if fig is not None:
                        html += f"<h3>Search Path</h3>\n"
                        html += (
                            f"<p>Every test the search ran, and the frontier it traced. "
                            f"Each failure steps up {escalate_var}; each success advances "
                            f"{adaptive_var}.</p>\n"
                        )
                        html += f"<div>{self._fig_to_html(fig, div_id=f'staircase_{adaptive_var}', plot_name='staircase_path')}</div>\n"
                except Exception as e:
                    html += f'<p class="error">Error generating staircase plot: {str(e)}</p>\n'

            # Probe results summary table
            if probe_results:
                html += "<h3>Probe Results Summary</h3>\n"
                html += "<table>\n"
                html += "<tr><th>Configuration</th><th>Stop Value</th><th>Last Value Before Stop</th>"
                html += "<th>Iterations</th><th>Stop Reason</th></tr>\n"

                for probe_key, probe_data in probe_results.items():
                    stop_val = _probe_stop_value(probe_data)
                    last_val = _probe_last_value_before_stop(probe_data)
                    if stop_val is None:
                        stop_val = 'N/A'
                    if last_val is None:
                        last_val = 'N/A'
                    iterations = probe_data.get('iterations', 'N/A')
                    stop_reason = probe_data.get('stop_reason', 'N/A')
                    # Format stop_reason for display
                    stop_display = stop_reason.replace('_', ' ').title() if isinstance(stop_reason, str) else stop_reason

                    html += f"<tr><td>{probe_key}</td><td>{stop_val}</td><td>{last_val}</td>"
                    html += f"<td>{iterations}</td><td>{stop_display}</td></tr>\n"

                html += "</table>\n"

            # Trajectory plots for each metric
            for metric in metrics:
                try:
                    fig = self._create_adaptive_trajectory_plot(metric, adaptive_var, report_vars)
                    if fig is not None:
                        html += f"<h3>{metric} vs {adaptive_var}</h3>\n"
                        html += f"<p>Shows how {metric} changes as {adaptive_var} increases for each swept variable combination.</p>\n"
                        safe_metric = metric.replace(' ', '_')
                        html += f"<div>{self._fig_to_html(fig, div_id=f'adaptive_{safe_metric}_{adaptive_var}', plot_name=f'adaptive_{safe_metric}_trajectory')}</div>\n"
                except Exception as e:
                    html += f'<p class="error">Error generating trajectory plot for {metric}: {str(e)}</p>\n'

        return html

    def _get_escalate_var(self) -> Optional[str]:
        """Name of the escalating variable, or None if the run had none."""
        for var_name, var_info in self.metadata.get('variables', {}).items():
            if isinstance(var_info.get('escalate'), dict):
                return var_name
        return None

    def _get_escalate_values(self) -> List[Any]:
        """The escalation values in configured order."""
        name = self._get_escalate_var()
        if not name:
            return []
        escalate = self.metadata['variables'][name].get('escalate') or {}
        return list(escalate.get('values') or [])

    def _render_frontier_table(
        self, adaptive_var: str, escalate_var: str, probe_results: dict
    ) -> str:
        """
        Render the staircase frontier: how far each escalation value got.

        This is what a staircase search actually produces. The probe summary
        below it collapses to the final state only, which on its own hides
        the result.
        """
        multi_probe = len(probe_results) > 1
        html = "<h3>Search Frontier</h3>\n"
        html += (
            f"<p>The furthest <strong>{adaptive_var}</strong> each "
            f"<strong>{escalate_var}</strong> value reached. Read the other way, "
            f"the smallest {escalate_var} each {adaptive_var} needs.</p>\n"
        )
        html += "<table>\n<tr>"
        if multi_probe:
            html += "<th>Configuration</th>"
        html += (
            f"<th>{html_module.escape(escalate_var)}</th>"
            f"<th>Reached {html_module.escape(adaptive_var)}</th></tr>\n"
        )

        for probe_key, probe_data in probe_results.items():
            for point in _probe_frontier(probe_data):
                reached = point.get('last_value_before_stop')
                reached_str = (
                    "<em>nothing</em>" if reached is None
                    else html_module.escape(str(reached))
                )
                escalate_val = point.get(escalate_var, 'N/A')
                html += "<tr>"
                if multi_probe:
                    html += f"<td>{html_module.escape(str(probe_key))}</td>"
                html += (
                    f"<td>{html_module.escape(str(escalate_val))}</td>"
                    f"<td>{reached_str}</td></tr>\n"
                )

        html += "</table>\n"
        return html

    def _create_staircase_plot(
        self, adaptive_var: str, escalate_var: str, probe_results: dict
    ) -> Optional[go.Figure]:
        """
        Plot the search path: every test run, plus the frontier it traced.

        The escalation axis is drawn by position rather than by value, so
        rungs stay evenly spaced no matter how the values are distributed
        (1, 4, 16 would otherwise crowd the bottom of a linear axis).
        """
        adaptive_col = self._get_var_column(adaptive_var)
        escalate_col = self._get_var_column(escalate_var)
        if adaptive_col not in self.df.columns or escalate_col not in self.df.columns:
            return None

        values = self._get_escalate_values()
        if not values:
            return None
        position = {v: i for i, v in enumerate(values)}

        def _rung(value):
            if value in position:
                return position[value]
            # Values arrive from the results file and may have changed type
            for known, idx in position.items():
                if str(known) == str(value):
                    return idx
            return None

        def _succeeded(row) -> bool:
            rc = row.get('metadata.returncode')
            if rc is not None and not pd.isna(rc):
                return int(rc) == 0
            return str(row.get('metadata.executor_status', '')).upper() == 'SUCCEEDED'

        passed_x, passed_y, failed_x, failed_y = [], [], [], []
        for _, row in self.df.iterrows():
            rung = _rung(row[escalate_col])
            if rung is None:
                continue
            if _succeeded(row):
                passed_x.append(row[adaptive_col])
                passed_y.append(rung)
            else:
                failed_x.append(row[adaptive_col])
                failed_y.append(rung)

        if not passed_x and not failed_x:
            return None

        fig = go.Figure()

        # Frontier first, so the markers sit on top of the line
        colors = self.get_color_palette(max(len(probe_results), 1), self._get_user_colors())
        for i, (probe_key, probe_data) in enumerate(probe_results.items()):
            frontier = _probe_frontier(probe_data)
            fx, fy = [], []
            for point in frontier:
                reached = point.get('last_value_before_stop')
                rung = _rung(point.get(escalate_var))
                if reached is None or rung is None:
                    continue
                fx.append(reached)
                fy.append(rung)
            if len(fx) < 2:
                continue
            label = 'Frontier' if len(probe_results) == 1 else f'Frontier ({probe_key})'
            fig.add_trace(go.Scatter(
                x=fx, y=fy, mode='lines',
                name=label,
                line=dict(width=3, color=colors[i], shape='hv'),
                hovertemplate=(
                    f'{escalate_var} = %{{customdata}}<br>'
                    f'reached {adaptive_var} = %{{x}}<extra></extra>'
                ),
                customdata=[values[j] for j in fy],
            ))

        if passed_x:
            fig.add_trace(go.Scatter(
                x=passed_x, y=passed_y, mode='markers',
                name='Succeeded',
                marker=dict(size=13, color='#2ecc71', symbol='circle',
                            line=dict(width=1.5, color='#1e8449')),
                customdata=[values[j] for j in passed_y],
                hovertemplate=(
                    f'{adaptive_var} = %{{x}}<br>'
                    f'{escalate_var} = %{{customdata}}<br>succeeded<extra></extra>'
                ),
            ))
        if failed_x:
            fig.add_trace(go.Scatter(
                x=failed_x, y=failed_y, mode='markers',
                name='Stop condition met',
                marker=dict(size=13, color='#e74c3c', symbol='x',
                            line=dict(width=2, color='#c0392b')),
                customdata=[values[j] for j in failed_y],
                hovertemplate=(
                    f'{adaptive_var} = %{{x}}<br>'
                    f'{escalate_var} = %{{customdata}}<br>stop condition met<extra></extra>'
                ),
            ))

        fig.update_layout(
            title=f'Search path: {escalate_var} vs {adaptive_var}',
            xaxis_title=adaptive_var,
            yaxis_title=escalate_var,
            yaxis=dict(
                tickmode='array',
                tickvals=list(range(len(values))),
                ticktext=[str(v) for v in values],
            ),
            hovermode='closest',
            template='plotly_white',
            showlegend=True,
            legend=dict(x=0.02, y=0.98, bgcolor='rgba(255,255,255,0.8)'),
        )
        return fig

    def _create_adaptive_trajectory_plot(
        self, metric: str, adaptive_var: str, report_vars: List[str]
    ) -> Optional[go.Figure]:
        """
        Create a trajectory plot showing metric vs adaptive variable, grouped by swept combinations.

        Args:
            metric: Metric name to plot on Y axis
            adaptive_var: Adaptive variable name for X axis
            report_vars: List of swept variable names for grouping

        Returns:
            Plotly figure or None if data is insufficient
        """
        metric_col = self._get_metric_column(metric)
        adaptive_col = self._get_var_column(adaptive_var)

        if metric_col not in self.df.columns or adaptive_col not in self.df.columns:
            return None

        # Get swept variable columns (exclude the adaptive variable)
        swept_cols = []
        for var in report_vars:
            col = self._get_var_column(var)
            if col in self.df.columns and var != adaptive_var:
                swept_cols.append((var, col))

        # Build a group key for each row from the swept variables
        if swept_cols:
            self.df['__probe_group'] = self.df.apply(
                lambda row: ', '.join(f"{v}={row[c]}" for v, c in swept_cols),
                axis=1
            )
        else:
            self.df['__probe_group'] = 'all'

        # Group by probe group and adaptive variable, averaging across repetitions
        group_cols = ['__probe_group', adaptive_col]
        agg_dict = {metric_col: ['mean', 'std']}
        df_grouped = self.df.groupby(group_cols).agg(agg_dict).reset_index()
        df_grouped.columns = ['probe_group', 'adaptive_val', 'metric_mean', 'metric_std']
        df_grouped = df_grouped.sort_values(['probe_group', 'adaptive_val'])

        # Get probe groups and assign colors
        groups = df_grouped['probe_group'].unique()
        colors = self.get_color_palette(len(groups), self._get_user_colors())

        # Get adaptive results for marking found/failed values
        adaptive_results = self.metadata.get('adaptive_results', {}).get(adaptive_var, {})

        fig = go.Figure()

        for i, group in enumerate(groups):
            group_data = df_grouped[df_grouped['probe_group'] == group]
            x_vals = self._to_python_list(group_data['adaptive_val'])
            y_vals = self._to_python_list(group_data['metric_mean'])
            y_std = self._to_python_list(group_data['metric_std'])

            # Build hover text
            hover_texts = []
            for j, (_, row) in enumerate(group_data.iterrows()):
                parts = [
                    f"{group}",
                    f"{adaptive_var} = {row['adaptive_val']}",
                    f"{metric} = {row['metric_mean']:.4f}",
                ]
                if row['metric_std'] > 0:
                    parts.append(f"std = {row['metric_std']:.4f}")
                hover_texts.append("<br>".join(parts))

            # Main trace: line + markers
            fig.add_trace(go.Scatter(
                x=x_vals,
                y=y_vals,
                mode='lines+markers',
                name=group,
                marker=dict(size=10, color=colors[i], line=dict(width=1, color='white')),
                line=dict(color=colors[i], width=2),
                hovertemplate='%{text}<extra></extra>',
                text=hover_texts,
                legendgroup=group,
            ))

            # Mark the last value before the stop, and the value that stopped it
            probe_data = adaptive_results.get(group.replace(', ', ','))
            if probe_data:
                last_val = _probe_last_value_before_stop(probe_data)
                if last_val is not None:
                    last_rows = group_data[group_data['adaptive_val'] == last_val]
                    if not last_rows.empty:
                        last_y = self._to_python_list(last_rows['metric_mean'])[0]
                        fig.add_trace(go.Scatter(
                            x=[last_val],
                            y=[last_y],
                            mode='markers',
                            name=f'{group} (last before stop)',
                            marker=dict(
                                size=16, color=colors[i],
                                symbol='circle',
                                line=dict(width=3, color='#2ecc71'),
                            ),
                            hovertemplate=f'{group}<br>{adaptive_var} = {last_val} (last before stop)<br>{metric} = {last_y:.4f}<extra></extra>',
                            legendgroup=group,
                            showlegend=False,
                        ))

                stop_val = _probe_stop_value(probe_data)
                if stop_val is not None:
                    stop_rows = group_data[group_data['adaptive_val'] == stop_val]
                    if not stop_rows.empty:
                        stop_y = self._to_python_list(stop_rows['metric_mean'])[0]
                        fig.add_trace(go.Scatter(
                            x=[stop_val],
                            y=[stop_y],
                            mode='markers',
                            name=f'{group} (stop triggered)',
                            marker=dict(
                                size=16, color=colors[i],
                                symbol='x',
                                line=dict(width=3, color='#e74c3c'),
                            ),
                            hovertemplate=f'{group}<br>{adaptive_var} = {stop_val} (stop triggered)<br>{metric} = {stop_y:.4f}<extra></extra>',
                            legendgroup=group,
                            showlegend=False,
                        ))

        fig.update_layout(
            title=f'{metric} vs {adaptive_var} (Adaptive Probing)',
            xaxis_title=adaptive_var,
            yaxis_title=metric,
            hovermode='closest',
            template='plotly_white',
            showlegend=True,
            legend=dict(x=0.02, y=0.98, bgcolor='rgba(255,255,255,0.8)'),
        )

        # Clean up temporary column
        if '__probe_group' in self.df.columns:
            self.df.drop(columns=['__probe_group'], inplace=True)

        return fig

    # ------------------------------------------------------------------ #
    # Resource Sampling Section
    # ------------------------------------------------------------------ #

    # Filename for the resource summary CSV (duplicated from runner.py to avoid cross-layer import)
    _RESOURCE_SUMMARY_FILENAME = "__iops_resource_summary.csv"

    # Resource metrics to visualize, grouped by category
    # Each tuple: (column_name, display_label, unit)
    _CPU_MEMORY_METRICS = [
        ("cpu_avg_pct", "Avg CPU Utilization", "%"),
        ("cpu_max_pct", "Peak CPU Utilization", "%"),
        ("cpu_imbalance_pct", "CPU Imbalance", "%"),
        ("mem_peak_gb", "Peak Memory", "GB"),
        ("mem_avg_gb", "Avg Memory", "GB"),
    ]

    _GPU_METRICS = [
        ("gpu_avg_utilization_pct", "Avg GPU Utilization", "%"),
        ("gpu_max_utilization_pct", "Peak GPU Utilization", "%"),
        ("gpu_avg_power_w", "Avg Power Draw", "W"),
        ("gpu_max_power_w", "Peak Power Draw", "W"),
        ("gpu_energy_j", "Energy Consumed", "J"),
        ("gpu_avg_temperature_c", "Avg Temperature", "\u00b0C"),
        ("gpu_max_temperature_c", "Peak Temperature", "\u00b0C"),
        ("gpu_mem_peak_mib", "Peak GPU Memory", "MiB"),
    ]

    _IO_METRICS = [
        ("io_read_gb", "Total Read", "GB"),
        ("io_write_gb", "Total Written", "GB"),
        ("io_disk_read_gb", "Read from Block Devices", "GB"),
        ("io_disk_write_gb", "Written to Block Devices", "GB"),
        ("io_nfs_read_gb", "Read from NFS", "GB"),
        ("io_nfs_write_gb", "Written to NFS", "GB"),
        ("io_read_mbs_avg", "Avg Read Throughput (whole run)", "MB/s"),
        ("io_write_mbs_avg", "Avg Write Throughput (whole run)", "MB/s"),
        ("io_read_mbs_active", "Avg Read Throughput (while active)", "MB/s"),
        ("io_write_mbs_active", "Avg Write Throughput (while active)", "MB/s"),
        ("io_read_mbs_peak_per_node", "Peak Read Throughput (per node)", "MB/s"),
        ("io_write_mbs_peak_per_node", "Peak Write Throughput (per node)", "MB/s"),
        ("io_read_iops_avg", "Avg Read Operations", "ops/s"),
        ("io_write_iops_avg", "Avg Write Operations", "ops/s"),
    ]

    def _generate_resource_sampling_section(self, report_vars: List[str]) -> str:
        """
        Generate Resource Sampling section with a summary table.

        Loads __iops_resource_summary.csv and generates a summary table showing
        min/max/mean for each resource metric. Resource metrics are also merged
        into the main DataFrame (by load_results) so users can create custom
        plots with them in the reporting.metrics configuration.

        Returns:
            HTML string for the section, or empty string if no data available
        """
        if not self.report_config.sections.resource_sampling:
            return ""

        # Load the resource summary CSV
        summary_path = self.workdir / self._RESOURCE_SUMMARY_FILENAME
        if not summary_path.exists():
            return ""

        try:
            df = pd.read_csv(summary_path)
        except Exception:
            return ""

        if df.empty:
            return ""

        # Detect available metric categories
        cpu_metrics = [(col, label, unit) for col, label, unit in self._CPU_MEMORY_METRICS if col in df.columns]
        gpu_metrics = [(col, label, unit) for col, label, unit in self._GPU_METRICS if col in df.columns]
        io_metrics = [(col, label, unit) for col, label, unit in self._IO_METRICS if col in df.columns]

        if not cpu_metrics and not gpu_metrics and not io_metrics:
            return ""

        html = '<div class="metric-section">\n'
        html += "<h2>Resource Sampling</h2>\n"
        html += "<p>Resource metrics collected during benchmark execution by IOPS probes. "
        html += "These metrics are available for custom plots in the <code>reporting.metrics</code> "
        html += "configuration (see <code>report_config.yaml</code>).</p>\n"

        # Summary table
        html += "<details open>\n<summary>Resource Metrics Summary</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Metric</th><th>Min</th><th>Max</th><th>Mean</th><th>Unit</th></tr>\n"

        for col, label, unit in cpu_metrics + gpu_metrics + io_metrics:
            if col not in df.columns:
                continue
            series = pd.to_numeric(df[col], errors='coerce').dropna()
            if series.empty:
                continue
            html += (
                f"<tr><td>{label}</td>"
                f"<td>{series.min():.2f}</td>"
                f"<td>{series.max():.2f}</td>"
                f"<td>{series.mean():.2f}</td>"
                f"<td>{unit}</td></tr>\n"
            )

        html += "</table>\n</div>\n</details>\n"
        html += '</div>\n'
        return html

    def _generate_hardware_counters_section(self, report_vars: List[str]) -> str:
        """
        Generate the Hardware Counters section (PAPI probe metrics).

        Shows min/mean/max across executions of the metrics registered in run
        metadata by the PAPI probe (script ``__iops_papi``). Returns an empty
        string when the section is disabled or the probe recorded no metric.
        A parser metric that happens to be named ``papi_*`` is not included.
        """
        if not self.report_config.sections.hardware_counters:
            return ""
        df = getattr(self, 'df', None)
        if df is None or df.empty:
            return ""

        prefix = self._get_metric_column("")
        cols = sorted(
            prefix + name for name in self._papi_metric_names()
            if prefix + name in df.columns
        )
        if not cols:
            return ""

        rows = ""
        for col in cols:
            series = pd.to_numeric(df[col], errors='coerce').dropna()
            if series.empty:
                continue
            name = html_module.escape(col[len(prefix):])
            rows += (
                f"<tr><td>{name}</td>"
                f"<td>{series.min():.6g}</td>"
                f"<td>{series.mean():.6g}</td>"
                f"<td>{series.max():.6g}</td></tr>\n"
            )
        if not rows:
            return ""

        html = '<div class="metric-section">\n'
        html += "<h2>Hardware Counters</h2>\n"
        html += "<p>Hardware counters collected by the PAPI probe, per region. "
        html += "These metrics are available for custom plots in the "
        html += "<code>reporting.metrics</code> configuration.</p>\n"
        html += "<details open>\n<summary>Hardware Counters Summary</summary>\n"
        html += '<div class="details-content">\n<table>\n'
        html += "<tr><th>Metric</th><th>Min</th><th>Mean</th><th>Max</th></tr>\n"
        html += rows
        html += "</table>\n</div>\n</details>\n</div>\n"
        return html

    def _generate_custom_plots_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """Generate custom plots section based on user-defined reporting config."""
        from iops.reporting.plots import create_plot

        # Custom plots are driven by report_config.metrics. Resource sampling
        # metrics are excluded from the benchmark `metrics` list but remain
        # plottable here, so include any configured metric (benchmark metrics
        # first to preserve their order, then extras such as resource metrics).
        plot_metrics = list(metrics) + [
            m for m in self.report_config.metrics if m not in metrics
        ]

        # Check if any custom plots are defined
        has_any_plots = False
        for metric in plot_metrics:
            if metric in self.report_config.metrics and len(self.report_config.metrics[metric].plots) > 0:
                has_any_plots = True
                break

        if not has_any_plots:
            return ""  # No custom plots defined, return empty

        html = '<div class="metric-section">\n'
        html += "<h2>Custom Metric Plots</h2>\n"
        html += "<p>User-defined plots from the reporting configuration.</p>\n"

        for metric in plot_metrics:
            if metric not in self.report_config.metrics:
                continue

            metric_plots = self.report_config.metrics[metric].plots
            if not metric_plots:
                continue

            metric_col = self._get_metric_column(metric)
            if metric_col not in self.df.columns:
                html += f"<p>Metric '{metric}' not found in results.</p>\n"
                continue

            html += f"<h3>{metric}</h3>\n"

            for plot_config in metric_plots:
                # Handle per_variable plots
                if plot_config.per_variable:
                    for var in report_vars:
                        var_config = PlotConfig(
                            type=plot_config.type,
                            x_var=var,
                            y_var=plot_config.y_var,
                            z_metric=plot_config.z_metric,
                            group_by=plot_config.group_by,
                            color_by=plot_config.color_by,
                            title=plot_config.title or f"{metric} vs {var}",
                            xaxis_label=plot_config.xaxis_label,
                            yaxis_label=plot_config.yaxis_label,
                            log_x=plot_config.log_x,
                            log_y=plot_config.log_y,
                            colorscale=plot_config.colorscale,
                            show_error_bars=plot_config.show_error_bars,
                            show_outliers=plot_config.show_outliers,
                            height=plot_config.height,
                            width=plot_config.width,
                            per_variable=False,
                        )
                        try:
                            plot = create_plot(
                                plot_type=var_config.type,
                                df=self.df,
                                metric=metric,
                                plot_config=var_config,
                                theme=self.report_config.theme,
                                var_column_fn=self._get_var_column,
                                metric_column_fn=self._get_metric_column,
                            )
                            fig = plot.generate()
                            html += '<div class="plot-container">\n'
                            html += self._fig_to_html(fig, plot_name=f'{metric}_{var_config.type}_{var}')
                            html += '</div>\n'
                        except Exception as e:
                            html += f'<p class="error">Error generating {var_config.type} plot for {var}: {str(e)}</p>\n'
                else:
                    # Single plot
                    try:
                        plot = create_plot(
                            plot_type=plot_config.type,
                            df=self.df,
                            metric=metric,
                            plot_config=plot_config,
                            theme=self.report_config.theme,
                            var_column_fn=self._get_var_column,
                            metric_column_fn=self._get_metric_column,
                        )
                        fig = plot.generate()
                        html += '<div class="plot-container">\n'
                        html += self._fig_to_html(fig, plot_name=f'{metric}_{plot_config.type}')
                        html += '</div>\n'
                    except Exception as e:
                        html += f'<p class="error">Error generating {plot_config.type} plot: {str(e)}</p>\n'

        html += '</div>\n'
        return html

    def _create_bayesian_metric_evolution_plot(
        self, target_metric: str, objective: str, n_initial_points: int, report_vars: List[str]
    ) -> go.Figure:
        """
        Create plot showing metric evolution over Bayesian optimization iterations.

        Shows:
        - Observed metric values at each iteration
        - Running best (cumulative max/min)
        - Distinction between exploration and exploitation phases
        - Variable values on hover
        """
        metric_col = self._get_metric_column(target_metric)

        # Get variable columns
        var_cols = []
        for var in report_vars:
            col = self._get_var_column(var)
            if col in self.df.columns:
                var_cols.append((var, col))

        # Build aggregation dict - metric mean and first value for each variable
        agg_dict = {metric_col: 'mean'}
        for var_name, col in var_cols:
            agg_dict[col] = 'first'  # Variables are same for all reps of same execution

        # Group by execution_id and compute mean across repetitions
        df_grouped = self.df.groupby('execution.execution_id').agg(agg_dict).reset_index()
        df_grouped = df_grouped.sort_values('execution.execution_id')

        # Use normalized iteration numbers (1, 2, 3, ...) for consistent x-axis
        execution_ids = self._to_python_list(df_grouped['execution.execution_id'].values)
        iterations = list(range(1, len(df_grouped) + 1))
        metric_values = self._to_python_list(df_grouped[metric_col].values)

        # Build hover text with variable values (include actual execution ID)
        hover_texts = []
        for i, (idx, row) in enumerate(df_grouped.iterrows()):
            hover_parts = [f"Iteration: {iterations[i]} (exec_id: {int(row['execution.execution_id'])})"]
            hover_parts.append(f"{target_metric}: {row[metric_col]:.4f}")
            hover_parts.append("")  # Empty line separator
            for var_name, col in var_cols:
                hover_parts.append(f"{var_name}: {row[col]}")
            hover_texts.append("<br>".join(hover_parts))

        # Compute running best
        if objective == 'maximize':
            running_best = self._to_python_list(pd.Series(metric_values).cummax().values)
        else:
            running_best = self._to_python_list(pd.Series(metric_values).cummin().values)

        # Create figure with two traces
        fig = go.Figure()

        # Observed values with phase coloring (blue for exploration, green for exploitation)
        colors = ['#3498db' if i < n_initial_points else '#2ecc71' for i in range(len(iterations))]

        fig.add_trace(go.Scatter(
            x=iterations,
            y=metric_values,
            mode='markers+lines',
            name='Observed',
            marker=dict(size=10, color=colors, line=dict(width=1, color='white')),
            line=dict(color='lightgray', width=1),
            hovertemplate='%{text}<extra></extra>',
            text=hover_texts
        ))

        # Running best
        fig.add_trace(go.Scatter(
            x=iterations,
            y=running_best,
            mode='lines',
            name=f'Best so far ({objective})',
            line=dict(color='#e74c3c', width=3, dash='dash'),
            hovertemplate='Iteration %{x}<br>Best: %{y:.4f}<extra></extra>'
        ))

        # Add vertical line at end of exploration phase
        if n_initial_points > 0 and n_initial_points < len(iterations):
            fig.add_vline(
                x=n_initial_points,
                line=dict(color='orange', width=2, dash='dot'),
                annotation_text='End of Random Exploration',
                annotation_position='top'
            )

        fig.update_layout(
            title=f'{target_metric} Evolution Over Iterations',
            xaxis_title='Iteration',
            yaxis_title=target_metric,
            hovermode='closest',
            template='plotly_white',
            showlegend=True,
            legend=dict(x=0.02, y=0.98, bgcolor='rgba(255,255,255,0.8)')
        )

        return fig

    def _create_bayesian_parameter_evolution_plot(
        self, report_vars: List[str], target_metric: str, objective: str, n_initial_points: int
    ) -> go.Figure:
        """
        Create subplot showing evolution of each parameter over iterations.

        Each parameter gets its own subplot showing values explored over time,
        colored by the metric value achieved.
        """
        metric_col = self._get_metric_column(target_metric)

        # Group by execution_id and compute mean across repetitions
        agg_dict = {metric_col: 'mean'}
        for var in report_vars:
            var_col = self._get_var_column(var)
            agg_dict[var_col] = 'first'  # Parameters should be same for all repetitions

        df_grouped = self.df.groupby('execution.execution_id').agg(agg_dict).reset_index()
        df_grouped = df_grouped.sort_values('execution.execution_id')

        # Use normalized iteration numbers (1, 2, 3, ...) for consistent x-axis
        iterations = list(range(1, len(df_grouped) + 1))
        metric_values = self._to_python_list(df_grouped[metric_col].values)

        # Create subplots - one per parameter
        n_params = len(report_vars)
        fig = make_subplots(
            rows=n_params, cols=1,
            subplot_titles=[f'{var} Evolution' for var in report_vars],
            vertical_spacing=0.15 / max(n_params, 1)
        )

        for idx, var in enumerate(report_vars, 1):
            var_col = self._get_var_column(var)
            param_values = self._to_python_list(df_grouped[var_col].values)

            # Get unique sorted values for this parameter
            unique_values = self._to_python_list(sorted(df_grouped[var_col].unique()))

            fig.add_trace(
                go.Scatter(
                    x=iterations,
                    y=param_values,
                    mode='markers+lines',
                    marker=dict(
                        size=10,
                        color=metric_values,
                        colorscale='Viridis',
                        showscale=(idx == 1),  # Only show colorbar for first subplot
                        colorbar=dict(
                            title=target_metric,
                            x=1.1
                        ),
                        line=dict(width=1, color='white')
                    ),
                    line=dict(color='lightgray', width=1),
                    name=var,
                    showlegend=False,
                    hovertemplate=f'{var}: %{{y}}<br>{target_metric}: %{{marker.color:.4f}}<extra></extra>'
                ),
                row=idx, col=1
            )

            # Add vertical line at end of exploration phase
            if n_initial_points > 0 and n_initial_points < len(iterations):
                fig.add_vline(
                    x=n_initial_points,
                    line=dict(color='orange', width=1, dash='dot'),
                    row=idx, col=1
                )

            # Update y-axis to show only tested values
            fig.update_yaxes(
                tickmode='array',
                tickvals=unique_values,
                ticktext=[str(v) for v in unique_values],
                row=idx, col=1
            )

        fig.update_xaxes(title_text='Iteration', row=n_params, col=1)
        fig.update_layout(
            height=250 * n_params,
            title_text='Parameter Values Explored Over Iterations',
            showlegend=False,
            template='plotly_white',
            hovermode='closest'
        )

        return fig

    def _create_bayesian_2d_space_plot(
        self, report_vars: List[str], target_metric: str, objective: str, n_initial_points: int
    ) -> go.Figure:
        """
        Create 2D scatter plot showing exploration of parameter space.

        Only works when exactly 2 parameters are swept.
        Shows sequence of exploration with iteration numbers.
        """
        if len(report_vars) != 2:
            # Return empty figure if not exactly 2 parameters
            return go.Figure()

        var1, var2 = report_vars
        var1_col = self._get_var_column(var1)
        var2_col = self._get_var_column(var2)
        metric_col = self._get_metric_column(target_metric)

        # Group by execution_id and compute mean across repetitions
        df_grouped = self.df.groupby('execution.execution_id').agg({
            var1_col: 'first',
            var2_col: 'first',
            metric_col: 'mean'
        }).reset_index()
        df_grouped = df_grouped.sort_values('execution.execution_id')

        iterations = df_grouped['execution.execution_id'].values
        var1_values = df_grouped[var1_col].values
        var2_values = df_grouped[var2_col].values
        metric_values = df_grouped[metric_col].values

        # Split into exploration and exploitation phases
        exploration_mask = iterations <= n_initial_points

        fig = go.Figure()

        # Exploration phase (random)
        if exploration_mask.any():
            fig.add_trace(go.Scatter(
                x=var1_values[exploration_mask],
                y=var2_values[exploration_mask],
                mode='markers+text',
                marker=dict(
                    size=15,
                    color=metric_values[exploration_mask],
                    colorscale='Viridis',
                    showscale=True,
                    colorbar=dict(title=target_metric),
                    line=dict(width=2, color='white'),
                    symbol='circle'
                ),
                text=[str(i) for i in iterations[exploration_mask]],
                textposition='middle center',
                textfont=dict(size=8, color='white'),
                name='Exploration',
                hovertemplate=f'{var1}: %{{x}}<br>{var2}: %{{y}}<br>{target_metric}: %{{marker.color:.4f}}<br>Iteration: %{{text}}<extra></extra>'
            ))

        # Exploitation phase (Bayesian-guided)
        exploitation_mask = ~exploration_mask
        if exploitation_mask.any():
            fig.add_trace(go.Scatter(
                x=var1_values[exploitation_mask],
                y=var2_values[exploitation_mask],
                mode='markers+text',
                marker=dict(
                    size=15,
                    color=metric_values[exploitation_mask],
                    colorscale='Viridis',
                    showscale=False,
                    line=dict(width=2, color='orange'),
                    symbol='diamond'
                ),
                text=[str(i) for i in iterations[exploitation_mask]],
                textposition='middle center',
                textfont=dict(size=8, color='white'),
                name='Optimization',
                hovertemplate=f'{var1}: %{{x}}<br>{var2}: %{{y}}<br>{target_metric}: %{{marker.color:.4f}}<br>Iteration: %{{text}}<extra></extra>'
            ))

        # Add lines connecting sequential iterations
        fig.add_trace(go.Scatter(
            x=var1_values,
            y=var2_values,
            mode='lines',
            line=dict(color='lightgray', width=1),
            showlegend=False,
            hoverinfo='skip'
        ))

        # Get unique values for axes
        unique_var1 = sorted(self.df[var1_col].unique())
        unique_var2 = sorted(self.df[var2_col].unique())

        fig.update_layout(
            title=f'2D Parameter Space Exploration<br><sub>Circles = Exploration, Diamonds = Optimization</sub>',
            xaxis_title=var1,
            yaxis_title=var2,
            hovermode='closest',
            template='plotly_white',
            showlegend=True,
            legend=dict(x=0.02, y=0.98, bgcolor='rgba(255,255,255,0.8)')
        )

        # Set categorical axes to show only tested values
        fig.update_xaxes(
            tickmode='array',
            tickvals=unique_var1,
            ticktext=[str(v) for v in unique_var1]
        )
        fig.update_yaxes(
            tickmode='array',
            tickvals=unique_var2,
            ticktext=[str(v) for v in unique_var2]
        )

        return fig

    def _create_bar_plot(self, metric: str, var: str) -> go.Figure:
        """Create bar plot of metric vs variable."""
        metric_col = self._get_metric_column(metric)
        var_col = self._get_var_column(var)

        df_grouped = self.df.groupby(var_col)[metric_col].agg(['mean', 'std']).reset_index()
        df_grouped = df_grouped.sort_values(var_col)

        # Convert x values to strings to ensure categorical axis
        x_values = [str(x) for x in df_grouped[var_col]]

        fig = go.Figure()
        fig.add_trace(go.Bar(
            x=x_values,
            y=df_grouped['mean'],
            error_y=dict(type='data', array=df_grouped['std']),
            name=metric,
            text=[f'{v:.2f}' for v in df_grouped['mean']],
            textposition='outside'
        ))

        fig.update_layout(
            title=f"{metric} vs {var}",
            xaxis_title=var,
            yaxis_title=metric,
            template='plotly_white',
            height=500,
            xaxis=dict(type='category')  # Force categorical axis
        )

        return fig

    def _create_line_plot(self, metric: str, var1: str, var2: str) -> go.Figure:
        """Create line plot with multiple series."""
        metric_col = self._get_metric_column(metric)
        var1_col = self._get_var_column(var1)
        var2_col = self._get_var_column(var2)

        df_grouped = self.df.groupby([var1_col, var2_col])[metric_col].mean().reset_index()

        fig = go.Figure()

        # Get sorted unique values for consistent ordering
        all_var1_values = sorted(df_grouped[var1_col].unique())
        x_values = [str(x) for x in all_var1_values]

        # Get color palette for the series
        series_values = sorted(df_grouped[var2_col].unique())
        user_colors = self._get_user_colors()
        colors = self.get_color_palette(len(series_values), user_colors)

        for idx, val2 in enumerate(series_values):
            df_slice = df_grouped[df_grouped[var2_col] == val2].sort_values(var1_col)

            # Map var1 values to categorical strings
            x_slice = [str(x) for x in df_slice[var1_col]]

            fig.add_trace(go.Scatter(
                x=x_slice,
                y=df_slice[metric_col],
                mode='lines+markers',
                name=f'{var2}={val2}',
                marker=dict(size=10, color=colors[idx]),
                line=dict(color=colors[idx])
            ))

        fig.update_layout(
            title=f"{metric} vs {var1} (grouped by {var2})",
            xaxis_title=var1,
            yaxis_title=metric,
            template='plotly_white',
            height=500,
            hovermode='x unified',
            xaxis=dict(
                type='category',
                categoryorder='array',
                categoryarray=x_values
            )
        )

        return fig

    def _create_heatmap(self, metric: str, var1: str, var2: str) -> go.Figure:
        """Create heatmap for 2D parameter space."""
        metric_col = self._get_metric_column(metric)
        var1_col = self._get_var_column(var1)
        var2_col = self._get_var_column(var2)

        pivot = self.df.groupby([var1_col, var2_col])[metric_col].mean().reset_index().pivot(
            index=var2_col, columns=var1_col, values=metric_col
        )

        # Convert to strings for categorical axes
        x_labels = [str(x) for x in sorted(pivot.columns)]
        y_labels = [str(y) for y in sorted(pivot.index)]

        # Reindex to ensure proper ordering
        pivot = pivot.reindex(index=sorted(pivot.index), columns=sorted(pivot.columns))

        fig = go.Figure(data=go.Heatmap(
            z=pivot.values,
            x=x_labels,
            y=y_labels,
            colorscale='Viridis',
            hovertemplate=f'{var1}=%{{x}}<br>{var2}=%{{y}}<br>{metric}=%{{z:.4f}}<extra></extra>',
            colorbar=dict(title=metric)
        ))

        fig.update_layout(
            title=f"Heatmap: {metric} by {var1} and {var2}",
            xaxis_title=var1,
            yaxis_title=var2,
            template='plotly_white',
            height=500,
            xaxis=dict(type='category'),
            yaxis=dict(type='category')
        )

        return fig

    def _create_3d_scatter(self, metric: str, var1: str, var2: str, var3: str) -> go.Figure:
        """Create 3D scatter plot for 3 variables."""
        metric_col = self._get_metric_column(metric)
        var1_col = self._get_var_column(var1)
        var2_col = self._get_var_column(var2)
        var3_col = self._get_var_column(var3)

        df_grouped = self.df.groupby([var1_col, var2_col, var3_col])[metric_col].mean().reset_index()

        # Get unique values for each axis
        var1_vals = sorted(df_grouped[var1_col].unique())
        var2_vals = sorted(df_grouped[var2_col].unique())
        var3_vals = sorted(df_grouped[var3_col].unique())

        fig = go.Figure(data=go.Scatter3d(
            x=df_grouped[var1_col],
            y=df_grouped[var2_col],
            z=df_grouped[var3_col],
            mode='markers',
            marker=dict(
                size=10,
                color=df_grouped[metric_col],
                colorscale='Viridis',
                showscale=True,
                colorbar=dict(title=metric)
            ),
            text=[f'{metric}: {v:.4f}' for v in df_grouped[metric_col]],
            hovertemplate=f'{var1}=%{{x}}<br>{var2}=%{{y}}<br>{var3}=%{{z}}<br>%{{text}}<extra></extra>'
        ))

        fig.update_layout(
            title=f"3D Scatter: {metric} by {var1}, {var2}, {var3}",
            scene=dict(
                xaxis=dict(
                    title=var1,
                    tickmode='array',
                    tickvals=var1_vals,
                    ticktext=[str(v) for v in var1_vals]
                ),
                yaxis=dict(
                    title=var2,
                    tickmode='array',
                    tickvals=var2_vals,
                    ticktext=[str(v) for v in var2_vals]
                ),
                zaxis=dict(
                    title=var3,
                    tickmode='array',
                    tickvals=var3_vals,
                    ticktext=[str(v) for v in var3_vals]
                )
            ),
            template='plotly_white',
            height=600
        )

        return fig

    def _generate_variable_analysis_section(self, metrics: List[str], report_vars: List[str]) -> str:
        """
        Generate variable analysis section with key visualizations.

        This section provides:
        1. Parallel coordinates plot for multidimensional patterns
        2. Variable importance/contribution analysis
        """
        show_parallel = self.report_config.sections.parallel_coordinates
        show_impact = self.report_config.sections.variable_impact

        # Skip entire section if both are disabled
        if not show_parallel and not show_impact:
            return ""

        html = '<div class="metric-section">\n'
        html += "<h2>Variable Analysis & Relationships</h2>\n"
        html += "<p>Analysis of how variables relate to performance metrics.</p>\n"

        # 1. Parallel coordinates plot
        if show_parallel:
            html += "<h3>Parallel Coordinates Plot</h3>\n"
            html += "<p>Visualizes all variables simultaneously. Each line represents one configuration, "
            html += "colored by performance. Patterns and clusters reveal optimal parameter combinations.</p>\n"

            for metric in metrics:
                fig_parallel = self._create_parallel_coordinates(metric, report_vars)
                if fig_parallel is not None:
                    html += '<div class="plot-container">\n'
                    html += self._fig_to_html(fig_parallel, plot_name=f'parallel_coordinates_{metric}')
                    html += '</div>\n'

        # 2. Variable impact analysis
        if show_impact:
            html += "<h3>Variable Impact on Performance</h3>\n"
            html += "<div class='info-box'>\n"
            html += "<p><strong>Statistical Method:</strong> Variance decomposition analysis</p>\n"
            html += "<p>The impact score quantifies the proportion of total variance in the performance metric that is explained by each variable. "
            html += "For each variable, the metric values are grouped by the variable's levels, and the between-group variance is computed. "
            html += "The impact score is calculated as:</p>\n"
            html += "<p style='text-align: center; font-family: monospace; background-color: #f8f8f8; padding: 10px; margin: 10px 0;'>"
            html += "Impact = σ²_between / σ²_total</p>\n"
            html += "<p>where σ²_between is the variance of group means (weighted by group size) and σ²_total is the overall variance of the metric. "
            html += "This measure is analogous to the R² coefficient in regression or the eta-squared (η²) effect size in ANOVA. "
            html += "Values range from 0 (no effect) to 1 (variable fully determines the metric).</p>\n"
            html += "</div>\n"

            for metric in metrics:
                fig_impact = self._create_variable_impact_plot(metric, report_vars)
                if fig_impact is not None:
                    html += '<div class="plot-container">\n'
                    html += self._fig_to_html(fig_impact, plot_name=f'variable_impact_{metric}')
                    html += '</div>\n'

        html += '</div>\n'
        return html

    def _create_correlation_matrix(self, metric: str, report_vars: List[str]) -> Optional[go.Figure]:
        """Create correlation matrix heatmap for variables and metric."""
        try:
            metric_col = self._get_metric_column(metric)
            var_cols = [self._get_var_column(v) for v in report_vars]

            # Get relevant columns
            cols_to_analyze = var_cols + [metric_col]
            df_corr = self.df[cols_to_analyze].copy()

            # Filter out rows with NaN metric values
            df_corr = df_corr[df_corr[metric_col].notna()]

            if len(df_corr) == 0:
                return None

            # Group by variables and compute mean metric
            df_grouped = df_corr.groupby(var_cols)[metric_col].mean().reset_index()

            # Compute correlation matrix
            corr_matrix = df_grouped.corr()

            # Create labels
            labels = report_vars + [metric]

            # Create heatmap
            fig = go.Figure(data=go.Heatmap(
                z=corr_matrix.values,
                x=labels,
                y=labels,
                colorscale='RdBu',
                zmid=0,
                zmin=-1,
                zmax=1,
                text=corr_matrix.values,
                texttemplate='%{text:.3f}',
                textfont={"size": 10},
                colorbar=dict(title='Correlation'),
                hovertemplate='%{x} vs %{y}<br>Correlation: %{z:.3f}<extra></extra>'
            ))

            fig.update_layout(
                title=f'Correlation Matrix - {metric}',
                xaxis_title='Variables',
                yaxis_title='Variables',
                template='plotly_white',
                height=500,
                width=600
            )

            return fig
        except Exception as e:
            return None

    def _create_parallel_coordinates(self, metric: str, report_vars: List[str]) -> Optional[go.Figure]:
        """Create parallel coordinates plot."""
        try:
            metric_col = self._get_metric_column(metric)
            var_cols = [self._get_var_column(v) for v in report_vars]

            # Filter out rows with NaN metric values
            df_clean = self.df[self.df[metric_col].notna()].copy()

            if len(df_clean) == 0:
                return None

            # Group by variables and compute mean metric
            df_grouped = df_clean.groupby(var_cols)[metric_col].mean().reset_index()

            # Prepare dimensions for parallel coordinates
            dimensions = []

            for var in report_vars:
                var_col = self._get_var_column(var)
                dimensions.append(dict(
                    label=var,
                    values=self._to_python_list(df_grouped[var_col])
                ))

            # Add metric as the last dimension and for coloring
            metric_values = self._to_python_list(df_grouped[metric_col])
            dimensions.append(dict(
                label=metric,
                values=metric_values
            ))

            fig = go.Figure(data=go.Parcoords(
                line=dict(
                    color=metric_values,
                    colorscale='Viridis',
                    showscale=True,
                    cmin=min(metric_values),
                    cmax=max(metric_values),
                    colorbar=dict(title=metric)
                ),
                dimensions=dimensions
            ))

            fig.update_layout(
                title=f'Parallel Coordinates - All Variables vs {metric}',
                template='plotly_white',
                height=600
            )

            return fig
        except Exception as e:
            return None

    def _create_variable_impact_plot(self, metric: str, report_vars: List[str]) -> Optional[go.Figure]:
        """
        Create bar plot showing impact of each variable on metric.

        Impact is measured as the ratio of between-group variance to total variance
        for each variable (similar to ANOVA F-statistic concept).
        """
        try:
            metric_col = self._get_metric_column(metric)

            # Filter out rows with NaN metric values
            df_clean = self.df[self.df[metric_col].notna()].copy()

            if len(df_clean) == 0:
                # No valid data points
                return None

            impacts = []
            for var in report_vars:
                var_col = self._get_var_column(var)

                # Group by this variable
                groups = df_clean.groupby(var_col)[metric_col].apply(list)

                # Calculate between-group and within-group variance
                overall_mean = df_clean[metric_col].mean()

                # Between-group variance
                between_var = sum(
                    len(group) * (np.mean(group) - overall_mean) ** 2
                    for group in groups
                ) / len(df_clean)

                # Total variance
                total_var = df_clean[metric_col].var()

                # Impact score (R-squared like measure)
                impact = between_var / total_var if total_var > 0 else 0
                impacts.append(impact)

            # Sort by impact
            sorted_indices = sorted(range(len(impacts)), key=lambda i: impacts[i], reverse=True)
            sorted_vars = [report_vars[i] for i in sorted_indices]
            sorted_impacts = [impacts[i] for i in sorted_indices]

            # Create bar plot
            fig = go.Figure(data=go.Bar(
                x=sorted_vars,
                y=sorted_impacts,
                marker=dict(
                    color=sorted_impacts,
                    colorscale='Viridis',
                    showscale=True,
                    colorbar=dict(title='Impact Score')
                ),
                text=[f'{v:.3f}' for v in sorted_impacts],
                textposition='outside'
            ))

            # Guard against a degenerate [0, 0] range when all impacts are zero
            # (e.g. constant metric values), which would hide the plot entirely.
            max_impact = max(sorted_impacts) if sorted_impacts else 0
            yaxis_range = [0, max_impact * 1.2] if max_impact > 0 else [0, 1]

            fig.update_layout(
                title=f'Variable Impact on {metric}<br><sub>Higher values indicate stronger influence on performance</sub>',
                xaxis_title='Variable',
                yaxis_title='Impact Score (Variance Explained)',
                yaxis=dict(range=yaxis_range),
                template='plotly_white',
                height=500
            )

            return fig
        except Exception as e:
            return None

    def _create_scatter_matrix(self, metric: str, report_vars: List[str]) -> Optional[go.Figure]:
        """Create scatter matrix showing pairwise variable relationships."""
        try:
            import numpy as np

            metric_col = self._get_metric_column(metric)
            var_cols = [self._get_var_column(v) for v in report_vars]

            # Filter out rows with NaN metric values
            df_clean = self.df[self.df[metric_col].notna()].copy()

            if len(df_clean) == 0:
                return None

            # Group by variables and compute mean metric
            df_grouped = df_clean.groupby(var_cols)[metric_col].mean().reset_index()

            # Limit to first 4 variables if more exist (to keep plot manageable)
            display_vars = report_vars[:4] if len(report_vars) > 4 else report_vars
            display_var_cols = [self._get_var_column(v) for v in display_vars]

            n_vars = len(display_vars)

            # Create subplots
            fig = make_subplots(
                rows=n_vars, cols=n_vars,
                subplot_titles=[f'{v1} vs {v2}' if i != j else f'{v1} distribution'
                               for i, v1 in enumerate(display_vars)
                               for j, v2 in enumerate(display_vars)],
                vertical_spacing=0.05,
                horizontal_spacing=0.05
            )

            # Add scatter plots
            for i, var1 in enumerate(display_vars, 1):
                var1_col = self._get_var_column(var1)
                for j, var2 in enumerate(display_vars, 1):
                    var2_col = self._get_var_column(var2)

                    if i == j:
                        # Diagonal: histogram
                        fig.add_trace(
                            go.Histogram(
                                x=df_grouped[var1_col],
                                name=var1,
                                showlegend=False,
                                marker=dict(color='lightblue')
                            ),
                            row=i, col=j
                        )
                    else:
                        # Off-diagonal: scatter plot
                        fig.add_trace(
                            go.Scatter(
                                x=df_grouped[var2_col],
                                y=df_grouped[var1_col],
                                mode='markers',
                                marker=dict(
                                    size=10,
                                    color=df_grouped[metric_col],
                                    colorscale='Viridis',
                                    showscale=(i == 1 and j == n_vars),  # Show colorbar once
                                    colorbar=dict(
                                        title=metric,
                                        x=1.1
                                    ) if (i == 1 and j == n_vars) else None,
                                    line=dict(width=0.5, color='white')
                                ),
                                showlegend=False,
                                hovertemplate=f'{var2}: %{{x}}<br>{var1}: %{{y}}<br>{metric}: %{{marker.color:.2f}}<extra></extra>'
                            ),
                            row=i, col=j
                        )

                    # Update axes labels
                    if j == 1:
                        fig.update_yaxes(title_text=var1, row=i, col=j)
                    if i == n_vars:
                        fig.update_xaxes(title_text=var2, row=i, col=j)

            fig.update_layout(
                title=f'Pairwise Variable Relationships - Colored by {metric}',
                template='plotly_white',
                height=250 * n_vars,
                showlegend=False
            )

            return fig
        except Exception as e:
            return None

    def _generate_config_section(self) -> str:
        """Generate a collapsible section showing the original YAML configuration."""
        config_path = self.workdir / "__iops_config.yaml"
        if not config_path.exists():
            return ""

        try:
            config_text = config_path.read_text()
        except Exception:
            return ""

        if not config_text.strip():
            return ""

        escaped = html_module.escape(config_text)

        html = '<h2>Configuration</h2>\n'
        html += '<details>\n'
        html += '<summary>YAML Configuration</summary>\n'
        html += '<div class="details-content">\n'
        html += f'<pre>{escaped}</pre>\n'
        html += '</div>\n'
        html += '</details>\n'
        return html

    def _generate_footer(self) -> str:
        """Generate HTML footer."""
        run_ver = getattr(self, 'run_version', 'unknown')
        report_ver = getattr(self, 'report_version', _get_iops_version())

        if run_ver != 'unknown' and run_ver != report_ver:
            version_info = f"Run: v{run_ver} | Report: v{report_ver}"
        else:
            version_info = f"v{report_ver}"

        return f"""
    <div class="footer">
        <p>Generated by IOPS {version_info} - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
    </div>
</div>

<!-- Fullscreen overlay -->
<div id="fullscreen-overlay" class="fullscreen-overlay">
    <button class="fullscreen-close" onclick="closeFullscreen()">&times;</button>
    <div id="fullscreen-plot" class="fullscreen-plot"></div>
</div>

<script>
// Fullscreen functionality for Plotly plots
document.addEventListener('DOMContentLoaded', function() {{
    // Find all plotly graph divs and wrap them with fullscreen button
    const plotlyDivs = document.querySelectorAll('.plotly-graph-div');
    plotlyDivs.forEach(function(plotDiv, index) {{
        // Create wrapper if not already wrapped
        if (!plotDiv.parentElement.classList.contains('plot-wrapper')) {{
            const wrapper = document.createElement('div');
            wrapper.className = 'plot-wrapper';
            plotDiv.parentElement.insertBefore(wrapper, plotDiv);
            wrapper.appendChild(plotDiv);

            // Add fullscreen button
            const btn = document.createElement('button');
            btn.className = 'fullscreen-btn';
            btn.innerHTML = '&#x26F6; Fullscreen';
            btn.onclick = function() {{ openFullscreen(plotDiv); }};
            wrapper.appendChild(btn);
        }}
    }});
}});

function openFullscreen(plotDiv) {{
    const overlay = document.getElementById('fullscreen-overlay');
    const fullscreenPlot = document.getElementById('fullscreen-plot');

    // Get the original plot data and layout
    const originalData = plotDiv.data;
    const originalLayout = JSON.parse(JSON.stringify(plotDiv.layout));

    // Adjust layout for fullscreen
    originalLayout.autosize = true;
    delete originalLayout.height;
    delete originalLayout.width;

    // Create the fullscreen plot
    Plotly.newPlot(fullscreenPlot, originalData, originalLayout, {{
        displayModeBar: true,
        scrollZoom: true,
        displaylogo: false,
        responsive: true
    }});

    // Show overlay
    overlay.classList.add('active');
    document.body.style.overflow = 'hidden';

    // Trigger resize to fit
    Plotly.Plots.resize(fullscreenPlot);
}}

function closeFullscreen() {{
    const overlay = document.getElementById('fullscreen-overlay');
    const fullscreenPlot = document.getElementById('fullscreen-plot');

    overlay.classList.remove('active');
    document.body.style.overflow = '';

    // Clear the fullscreen plot
    Plotly.purge(fullscreenPlot);
}}

// Close fullscreen on Escape key
document.addEventListener('keydown', function(e) {{
    if (e.key === 'Escape') {{
        closeFullscreen();
    }}
}});
</script>

</body>
</html>
"""


def generate_report_from_workdir(
    workdir: Path,
    output_path: Optional[Path] = None,
    report_config: Optional[ReportingConfig] = None,
    export_plots: bool = False,
    plot_format: str = 'pdf'
) -> Path:
    """
    Convenience function to generate report from a workdir.

    Args:
        workdir: Path to benchmark working directory
        output_path: Optional custom output path
        report_config: Optional reporting configuration (overrides metadata config)
        export_plots: Whether to export plots as image files
        plot_format: Image format for exported plots (pdf, png, svg, jpg, webp)

    Returns:
        Path to generated HTML report
    """
    generator = ReportGenerator(
        workdir,
        report_config=report_config,
        export_plots=export_plots,
        plot_format=plot_format
    )
    generator.load_metadata()
    generator.load_results()
    return generator.generate_report(output_path)
