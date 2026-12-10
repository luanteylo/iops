# IOPS Test Suite

Comprehensive test suite for the IOPS benchmark framework.

## Running Tests

### Quick Start

Run all tests:
```bash
./run_tests.sh
```

### Options

```bash
# Verbose output
./run_tests.sh -v

# With coverage report
./run_tests.sh -c

# Run specific test file
./run_tests.sh -t test_config.py

# Combine options
./run_tests.sh -v -c
```

### Using pytest directly

```bash
# Run all tests
pytest tests/

# Run specific test file
pytest tests/test_config.py

# Run specific test function
pytest tests/test_config.py::test_load_valid_config

# Verbose output
pytest tests/ -v

# Show print statements
pytest tests/ -s

# Stop on first failure
pytest tests/ -x

# Run with coverage
pytest tests/ --cov=iops --cov-report=html
```

## Test Organization

### `conftest.py`
Shared fixtures for all tests:
- `tmp_workdir`: Temporary working directory
- `sample_config_dict`: Basic config dictionary
- `sample_config_file`: YAML config file

### `test_config.py`
Configuration loading and validation:
- Valid config loading
- Missing fields detection
- Variable configuration (sweep, derived)
- Parser validation
- Output settings

### `test_matrix.py`
Execution matrix generation:
- Basic matrix building
- Variable expansion
- Derived variable computation
- Execution ID assignment
- Lazy template rendering
- Cartesian product generation

### `test_cache.py`
Execution caching:
- Cache initialization
- Store and retrieve operations
- Cache misses
- Repetition isolation
- Parameter normalization
- Variable exclusion
- Cache updates

### `test_executors.py`
Executor implementations:
- Executor registry
- LocalExecutor submission
- Post-script execution
- Failure handling
- SlurmExecutor job submission
- Job ID parsing
- Metadata initialization

### `test_integration.py`
End-to-end workflows:
- Complete execution workflow
- Cache integration
- Post-script processing
- Result verification

### `test_papi_probe.py`
PAPI hardware-counter probe (`benchmark.probes.papi`): 188 tests in 18 classes. None needs PAPI: rank files are synthetic or come from `tests/fixtures/papi/`, and end-to-end runs use `tests/fixtures/papi/fake_papi_app.py`.

| Class | Tests | What it covers |
|-------|------:|----------------|
| `TestPapiConfig` | 30 | `probes.papi` parsing and validation: keys, defaults, `enabled`, events (including duplicates), `env` rules (ignored and invalid variables), `regions`, `aggregate`, Bayesian `objective_metric` on PAPI metrics |
| `TestPapiNaming` | 4 | Metric-name rules: lowercase, `PAPI_` prefix dropped, other characters replaced with `_` |
| `TestPapiReader` | 13 | Rank-file reader: instances and threads summed, ranks combined, invalid files skipped, only `papi_hl_output/` read, region filter, name collisions, real PAPI fixture |
| `TestPapiAggregate` | 13 | Combining ranks with `aggregate` (sum, mean, max, min), instance count as max, `papi_ranks_reported`, metric-name collisions |
| `TestPapiInjection` | 15 | `__iops_runtime_papi.sh` and `{{ papi.env }}`: exported variables, quoting, position after `#SBATCH`, user script wins, disabled probe, reserved variable `papi` |
| `TestPapiCollection` | 7 | Per-test collection in LocalExecutor: metrics merged, no-output warning, failed tests skipped, cache guard, probe never fails a test |
| `TestPapiEndToEnd` | 12 | Full IOPS runs with a fake PAPI application: results CSV, cache reuse rules, Bayesian objective, high-level API nested regions and threads, `create_folders_upfront`, disabled probe |
| `TestPapiSlurm` | 6 | Collection in SlurmExecutor and KickoffSingleAllocationExecutor, skipped on parser failure |
| `TestPapiPreflight` | 16 | Pre-flight check: `papi_avail`, unknown events, connector file, `KOKKOS_TOOLS_LIBS`, `perf_event_paranoid`, non-bash scripts; disables only for `executor: local` |
| `TestPapiTemplatedEvents` | 5 | Events as Jinja templates rendered per test; rendered events that are empty or contain a comma are rejected |
| `TestPapiCountsCsv` | 4 | Raw per-rank `__iops_papi_counts.csv` |
| `TestPapiReport` | 12 | Run metadata registration, Hardware Counters report section, custom plots, parser-less runs |
| `TestPapiImports` | 5 | Each `iops.papi` module can be imported first (no circular import) |
| `TestPapiShortNamesConfig` | 9 | Short event names: mapping form of `events` and its validation |
| `TestPapiShortNames` | 10 | Short event names in metric names, paired with rendered events, full names kept in `PAPI_EVENTS` and the CSV |
| `TestPapiInstantEvents` | 6 | Instantaneous events (`=instant`) averaged over region instances, counters still summed |
| `TestPapiShortNamesReviewFixes` | 6 | `=` qualifiers kept in event matching; cache reuse checks short names |
| `TestPapiOfficialConnectorNames` | 15 | Official Kokkos Tools connector names: `kokkosp_profile_region:` prefix removed from profile regions, kernels, copies and sections kept, bare and prefixed names in one file not merged, CSV region names |

<details>
<summary>All 188 tests</summary>

**`TestPapiConfig`**

- `test_papi_absent_is_none`
- `test_papi_minimal_defaults`
- `test_papi_enabled_false_keeps_section`
- `test_papi_non_bash_script_rejected[local]`
- `test_papi_non_bash_script_rejected[slurm]`
- `test_papi_non_bash_script_ok_when_disabled`
- `test_papi_non_bash_script_reported_by_check`
- `test_papi_null_is_absent`
- `test_papi_unknown_key_rejected`
- `test_papi_events_required`
- `test_papi_events_empty_rejected`
- `test_papi_event_blank_rejected`
- `test_papi_event_with_comma_rejected`
- `test_papi_event_duplicate_rejected`
- `test_papi_event_duplicate_instant_rejected`
- `test_papi_regions_empty_rejected`
- `test_papi_aggregate_invalid_rejected`
- `test_papi_aggregate_valid[sum]`
- `test_papi_aggregate_valid[mean]`
- `test_papi_aggregate_valid[max]`
- `test_papi_aggregate_valid[min]`
- `test_papi_env_values_stringified`
- `test_papi_env_invalid_name_rejected[A B]`
- `test_papi_env_invalid_name_rejected[KOKKOS-TOOLS-LIBS]`
- `test_papi_env_invalid_name_rejected[X;cmd]`
- `test_papi_env_invalid_name_rejected[1ABC]`
- `test_papi_env_invalid_name_rejected[]`
- `test_papi_env_null_value_rejected`
- `test_papi_env_bool_values_lowercase`
- `test_papi_env_ignored_vars_warn`
- `test_objective_metric_papi_accepted`
- `test_objective_metric_papi_in_configured_region_accepted`
- `test_objective_metric_papi_rejected_outside_regions`
- `test_objective_metric_papi_rejected_when_disabled`

**`TestPapiNaming`**

- `test_metric_name[TimeLoop-PAPI_TOT_CYC-papi_timeloop_tot_cyc]`
- `test_metric_name[TimeLoop-rapl:::PACKAGE_ENERGY:PACKAGE0-papi_timeloop_rapl___package_energy_package0]`
- `test_metric_name[a b-nvml:::Tesla_V100-PCIE-32GB:device_0:power-papi_a_b_nvml___tesla_v100_pcie_32gb_device_0_power]`
- `test_metric_name[x-cycles-papi_x_cycles]`

**`TestPapiReader`**

- `test_instances_summed_per_region`
- `test_threads_summed_count_is_max`
- `test_ranks_summed_by_default`
- `test_regions_filter`
- `test_regions_filter_matches_sanitized_names`
- `test_unmatched_region_warns_once`
- `test_non_numeric_value_skipped`
- `test_no_rank_files_returns_none`
- `test_real_fixture_parses[6.0.0.1-wiki]`
- `test_wiki_fixture_values`
- `test_invalid_rank_file_is_skipped`
- `test_only_current_output_dir_is_read`
- `test_sanitized_name_collision_warns_and_keeps_first`

**`TestPapiAggregate`**

- `test_reductions[sum-100]`
- `test_reductions[mean-50]`
- `test_reductions[max-60]`
- `test_reductions[min-40]`
- `test_count_is_max_whatever_aggregate[sum]`
- `test_count_is_max_whatever_aggregate[mean]`
- `test_count_is_max_whatever_aggregate[max]`
- `test_count_is_max_whatever_aggregate[min]`
- `test_ranks_reported`
- `test_mean_over_ranks_that_report_region`
- `test_cross_boundary_collision_warns_and_keeps_first`
- `test_event_named_count_does_not_overwrite_count`
- `test_region_cannot_clobber_ranks_reported`

**`TestPapiInjection`**

- `test_runtime_script_exports`
- `test_value_with_spaces_quoted`
- `test_injected_after_sbatch`
- `test_no_papi_default_probes_writes_nothing`
- `test_no_papi_script_unchanged`
- `test_disabled_papi_writes_nothing`
- `test_papi_only_probe_injects`
- `test_papi_env_template_value`
- `test_user_script_value_wins`
- `test_var_named_papi_rejected_when_probe_enabled`
- `test_var_named_papi_rejected_when_probe_disabled`
- `test_disabled_probe_papi_env_is_empty`
- `test_papi_env_follows_enabled_at_render_time`
- `test_papi_env_without_execution_dir`
- `test_var_named_papi_loads_without_probe`

**`TestPapiCollection`**

- `test_metrics_merged_on_success`
- `test_nothing_missing_when_all_reported`
- `test_missing_events_and_regions_recorded`
- `test_cache_entry_matches`
- `test_no_output_warns_and_adds_nothing`
- `test_failed_test_not_collected`
- `test_probe_absent_noop`
- `test_papi_active_false_for_mock_probes`
- `test_reader_exception_logged_once`

**`TestPapiEndToEnd`**

- `test_metrics_in_results_csv`
- `test_metrics_in_cache`
- `test_bayesian_objective_on_papi_metric`
- `test_hl_api_nested_regions_and_threads`
- `test_create_folders_upfront_collects_metrics`
- `test_create_folders_upfront_dry_run`
- `test_disabled_probe_papi_env_renders_empty`
- `test_local_preflight_without_papi_stops_before_any_test`
- `test_cli_run_without_papi_exits_nonzero`
- `test_no_papi_output_stops_after_first_test`
- `test_dropped_event_stops_after_first_test`
- `test_missing_region_stops_after_first_test`
- `test_missing_bayesian_objective_stops_after_first_test`
- `test_complete_results_do_not_stop`
- `test_failed_first_test_is_not_checked`
- `test_cached_first_test_is_not_checked`
- `test_parallel_run_stops`
- `test_stop_cancels_submitted_jobs`
- `test_cli_run_missing_counters_exits_nonzero`
- `test_cache_rerun_with_other_events_reexecutes`
- `test_cache_rerun_with_same_events_is_hit`
- `test_cache_without_papi_then_probe_enabled_reexecutes`
- `test_cache_without_probe_unchanged`

**`TestPapiSlurm`**

- `test_slurm_collects_rank_files`
- `test_kickoff_collects_rank_files`
- `test_slurm_hook_called_once_on_success`
- `test_kickoff_hook_called_once_on_success`
- `test_slurm_parser_failure_skips_papi`
- `test_kickoff_parser_failure_skips_papi`

**`TestPapiPreflight`**

- `test_all_good_keeps_enabled_no_warning`
- `test_missing_papi_avail_stops_local`
- `test_unknown_event_stops_local`
- `test_native_event_is_accepted`
- `test_instant_suffix_stripped_for_check`
- `test_templated_event_skipped`
- `test_missing_connector_stops_local`
- `test_local_failures_listed_in_one_error_after_warnings`
- `test_existing_connector_ok`
- `test_kokkos_tools_libs_in_environ_warns`
- `test_paranoid_3_warns`
- `test_slurm_preflight_never_disables`
- `test_slurm_unknown_events_warn_keep_enabled`
- `test_slurm_skips_paranoid`
- `test_event_check_timeout_counts_unknown`
- `test_probe_absent_runs_no_subprocess`

**`TestPapiTemplatedEvents`**

- `test_each_test_gets_own_events`
- `test_rendered_event_with_comma_raises`
- `test_rendered_empty_event_raises[]`
- `test_rendered_empty_event_raises[   ]`
- `test_preflight_makes_no_subprocess_call_for_templated`

**`TestPapiCountsCsv`**

- `test_rows_per_rank_region_event`
- `test_filtered_region_still_in_csv`
- `test_no_output_no_csv`
- `test_csv_failure_warns_once_and_keeps_metrics`

**`TestPapiReport`**

- `test_metrics_registered_once[1]`
- `test_metrics_registered_once[2]`
- `test_metrics_registered_for_cached_tests`
- `test_hardware_counters_section`
- `test_section_disabled`
- `test_run_without_papi_has_no_section`
- `test_custom_plot_on_papi_metric`
- `test_report_for_parser_less_papi_run`
- `test_parser_less_fallback_selection`
- `test_parser_less_fallback_empty_selection_uses_all`
- `test_parser_metrics_win_over_fallback`
- `test_parser_metric_named_papi_without_probe`

**`TestPapiImports`**

- `test_module_imports_first[env]`
- `test_module_imports_first[naming]`
- `test_module_imports_first[reader]`
- `test_module_imports_first[collect]`

**`TestPapiShortNamesConfig`**

- `test_mapping_form_parses`
- `test_list_form_has_no_names`
- `test_short_name_invalid_rejected`
- `test_short_name_count_rejected`
- `test_short_name_non_string_key_rejected`
- `test_mapping_duplicate_event_rejected`
- `test_mapping_empty_rejected`
- `test_mapping_blank_event_rejected`
- `test_mapping_event_with_comma_rejected`

**`TestPapiShortNames`**

- `test_metric_name_with_short`
- `test_reader_applies_short_names`
- `test_reader_keeps_papi_own_keys`
- `test_short_name_matches_ignoring_qualifier[x:power=instant-x:power]`
- `test_short_name_matches_ignoring_qualifier[x:power-x:power=instant]`
- `test_short_name_collision_first_wins`
- `test_config_without_event_names_uses_derived_names`
- `test_store_pairs_names_with_rendered_events`
- `test_counts_csv_keeps_full_names`
- `test_e2e_mapping_form`

**`TestPapiInstantEvents`**

- `test_instant_event_averaged_by_type`
- `test_instant_event_averaged_by_suffix`
- `test_delta_event_still_summed`
- `test_instant_event_averaged_across_threads`
- `test_instant_ranks_use_aggregate`
- `test_counts_csv_instant_is_per_rank_mean`

**`TestPapiShortNamesReviewFixes`**

- `test_event_key_strips_only_instant`
- `test_short_names_distinguish_equals_qualifiers`
- `test_mapping_same_event_with_and_without_instant_rejected`
- `test_cache_rejects_renamed_short_name`
- `test_cache_entry_without_names_counts_as_list_form`
- `test_store_records_short_names`

**`TestPapiOfficialConnectorNames`**

- `test_kokkos_region_name[kokkosp_profile_region:TimeLoop-TimeLoop]`
- `test_kokkos_region_name[kokkosp_profile_region:AMR: adapt-AMR: adapt]`
- `test_kokkos_region_name[kokkosp_profile_region:kokkosp_profile_region:x-kokkosp_profile_region:x]`
- `test_kokkos_region_name[kokkosp_profile_region:-kokkosp_profile_region:]`
- `test_kokkos_region_name[TimeLoop-TimeLoop]`
- `test_kokkos_region_name[kokkosp_parallel_for:Foo-kokkosp_parallel_for:Foo]`
- `test_kokkos_region_name[kokkosp_deep_copy-kokkosp_deep_copy]`
- `test_kokkos_region_name[IO:3-IO:3]`
- `test_configured_regions_match_official_names`
- `test_metric_names_same_for_both_connectors`
- `test_kernels_and_copies_keep_their_names`
- `test_kernel_selected_by_its_full_name`
- `test_rank_file_regions_use_stripped_names`
- `test_bare_and_prefixed_in_one_file_are_not_merged`
- `test_counts_csv_uses_stripped_region_names`

</details>


## Test Coverage

Current test coverage includes:
- ✅ Config loading and validation
- ✅ Execution matrix generation
- ✅ Variable expansion (sweep, derived, fixed)
- ✅ Cache operations (store, retrieve, update)
- ✅ Executor functionality (local, SLURM)
- ✅ Post-script execution
- ✅ End-to-end integration
- ✅ PAPI hardware-counter probe (`test_papi_probe.py`)

## Adding New Tests

### 1. Create Test File

Create a new file in `tests/` directory:
```python
# tests/test_myfeature.py
import pytest

def test_my_feature():
    """Test description."""
    assert True
```

### 2. Use Fixtures

Leverage existing fixtures from `conftest.py`:
```python
def test_with_config(sample_config_file):
    """Test using sample config."""
    config = load_config(sample_config_file)
    assert config.benchmark.name == "Test Benchmark"
```

### 3. Create Custom Fixtures

Add fixtures in `conftest.py` or in your test file:
```python
@pytest.fixture
def my_fixture():
    """Custom fixture."""
    return {"key": "value"}
```

### 4. Mock External Dependencies

Use `unittest.mock` for mocking:
```python
from unittest.mock import Mock, patch

def test_with_mock():
    with patch("module.function") as mock_func:
        mock_func.return_value = "mocked"
        # test code
```

## Best Practices

1. **One assertion per test**: Keep tests focused and simple
2. **Use descriptive names**: `test_config_missing_required_field` is better than `test_error`
3. **Test edge cases**: Test boundary conditions, empty inputs, invalid data
4. **Use fixtures**: Avoid code duplication, use fixtures for common setup
5. **Mock external dependencies**: Don't rely on external systems (SLURM, file systems)
6. **Clean up**: Use `tmp_path` fixture for temporary files, pytest cleans up automatically

## Running Before Commits

### Pre-commit Hook

Create `.git/hooks/pre-commit`:
```bash
#!/bin/bash
./run_tests.sh
```

Make it executable:
```bash
chmod +x .git/hooks/pre-commit
```

### Manual Check

Always run tests before committing:
```bash
./run_tests.sh
git add .
git commit -m "Your commit message"
```

## Troubleshooting

### Import Errors

If you see import errors, install IOPS in development mode:
```bash
pip install -e .
```

### Missing Dependencies

Install test dependencies:
```bash
pip install pytest pytest-mock pytest-cov
```

### Failed Tests

Run with verbose output to see details:
```bash
./run_tests.sh -v
```

Show print statements:
```bash
pytest tests/ -s
```

Stop on first failure:
```bash
pytest tests/ -x
```

## Continuous Integration

Tests are designed to run in CI/CD pipelines:
```yaml
# Example GitHub Actions
- name: Run tests
  run: |
    pip install -e .
    pip install pytest pytest-mock
    pytest tests/
```
