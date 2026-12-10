---
title: "PAPI Hardware Counters"
weight: 76
---

The PAPI probe records hardware counters (instructions, cycles, cache misses, RAPL package energy, NVML GPU energy and power, and any other event PAPI exposes) for each instrumented region of your application, and turns them into IOPS metrics. Those metrics are stored with the results, can be plotted like any parser metric, and can drive Bayesian search.

The probe is **opt-in**: nothing changes unless `benchmark.probes.papi` is present. IOPS never depends on PAPI. You install PAPI and the PAPI connector of [Kokkos Tools](https://github.com/kokkos/kokkos-tools) yourself, on the machine that runs the application.

---

## Table of Contents

1. [When to Use It](#when-to-use-it)
2. [Quick Start](#quick-start)
3. [Configuration Reference](#configuration-reference)
4. [Environment Variables](#environment-variables)
5. [Using `{{ papi.env }}`](#using--papi-env-)
6. [Events as Templates](#events-as-templates)
7. [Metrics](#metrics)
8. [Raw Per-Rank Values](#raw-per-rank-values)
9. [Cost and Accuracy](#cost-and-accuracy)
10. [GPU Components](#gpu-components)
11. [Pre-flight Checks](#pre-flight-checks)
12. [Report and Bayesian Search](#report-and-bayesian-search)
13. [Tested PAPI Versions](#tested-papi-versions)
14. [Troubleshooting](#troubleshooting)

---

## When to Use It

IOPS already has [resource samplers](../resource-tracing) (`resource_sampling`, `gpu_sampling`, `io_sampling`). They run in the background, look at the whole node at a fixed interval, and know nothing about your code. Use them for "how much CPU, memory, power did the node use during this run".

Use the PAPI probe when you need the counters **per region of the application**, for example "how many instructions and joules did the time loop use, separately from initialisation". The application marks regions (with Kokkos profiling regions, or with the PAPI high-level API), PAPI reads the counters at each region boundary, and IOPS reads the files PAPI writes.

| | Resource samplers | PAPI probe |
|---|---|---|
| Granularity | Whole node, every `sampling_interval` seconds | Per application region, at every region boundary |
| Needs application support | No | Yes (regions, via the Kokkos Tools PAPI connector or the PAPI high-level API) |
| Counters | CPU, memory, GPU and I/O summaries | Any PAPI event |
| Cost | Low, constant | Proportional to the number of regions measured (see [Cost and Accuracy](#cost-and-accuracy)) |

---

## Quick Start

```yaml
benchmark:
  probes:
    papi:
      events:
        - PAPI_TOT_INS
        - PAPI_TOT_CYC
      env:
        KOKKOS_TOOLS_LIBS: /opt/kokkos-tools/lib/libkp_papi_connector.so
```

IOPS then:

1. writes `__iops_runtime_papi.sh` in each execution directory and sources it from your script, right after the shebang and `#SBATCH` lines. The script exports `PAPI_EVENTS`, `PAPI_OUTPUT_DIRECTORY`, `PAPI_HL_VERBOSE=1` and your `env` entries, and creates the output directory;
2. lets your application run. PAPI writes one `rank_*.json` file per rank;
3. after a successful test, reads those files and stores the metrics (for example `papi_timeloop_tot_cyc`) with the test results.

---

## Configuration Reference

```yaml
benchmark:
  probes:
    papi:
      enabled: true          # default: true
      events: [...]          # required
      env: {...}             # default: {}
      regions: [...]         # default: every region found
      aggregate: sum         # default: sum
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` | When the `papi:` block is present the probe is on. Set `false` to keep the block but turn the probe off. Must be a boolean. |
| `events` | *(required)* | Non-empty list of PAPI event names, one per entry, or a mapping from a [short name](#short-event-names) to a PAPI event name. IOPS joins the event names with commas into `PAPI_EVENTS`, so an event containing a comma is rejected. Event names may be [Jinja templates](#events-as-templates). |
| `env` | `{}` | Extra environment variables exported to the run (typically `KOKKOS_TOOLS_LIBS`). Names must match `[A-Za-z_][A-Za-z0-9_]*`, and a variable without a value (`null`) is an error. Values are converted to strings (`true`/`false` for booleans). See [Environment Variables](#environment-variables). |
| `regions` | all regions | If set, only these regions are turned into metrics. Names are compared after [sanitizing](#naming), so `timeloop` matches the region `TimeLoop` and `Time Loop` matches `time-loop`. A configured region that no rank reports gets one warning, which lists the regions that were seen. Regions not listed are still written to the raw CSV. |
| `aggregate` | `sum` | How the values of one event are combined over ranks: `sum`, `mean`, `max` or `min`. |

Unknown keys under `papi` are an error.

### How ranks are combined

- `aggregate` applies to **event metrics**. Within one rank, counter events (instructions, cycles, energy) are summed over all threads and all instances of the region. Instantaneous events, which PAPI reads once at region end (an event written with `=instant`, such as power or temperature), are **averaged** over the instances instead, since adding up power readings means nothing. Across ranks, values are combined with `aggregate`.
- An event counts as instantaneous when PAPI's rank file gives it a type other than `delta` in `event_definitions`, or, if the file has no type for it, when the configured event ends with `=instant`.
- `mean` divides by the number of ranks that report that value, not by the total number of ranks.
- `papi_<region>_count` (the number of instances of the region) **always uses `max`** over ranks, whatever `aggregate` is set to. Summing instance counts over ranks would multiply them by the rank count. Within a rank the count is the max over threads.
- `papi_ranks_reported` counts the rank files that were read successfully. An invalid or truncated rank file (a rank killed while writing, a full quota) is skipped with one warning that names the file, and the other ranks are still combined. If every rank file is invalid, `papi_ranks_reported` is 0, no other PAPI metric is recorded, and `__iops_papi_counts.csv` holds only its header.

---

## Environment Variables

The generated script exports, in this order:

| Variable | Value |
|----------|-------|
| `PAPI_EVENTS` | `events`, rendered for this test and joined with commas |
| `PAPI_OUTPUT_DIRECTORY` | `<execution_dir>/__iops_papi` (one directory per repetition) |
| `PAPI_HL_VERBOSE` | `1` (always) |
| *your `env` entries* | exactly as given |

`env` values are exported literally, shell-quoted: they are not rendered as Jinja templates, and `$VAR` or `~` in a value is not expanded. Write the full path.

**`PAPI_EVENTS` and `PAPI_OUTPUT_DIRECTORY` in `env` are ignored.** IOPS owns them: events come from `events`, and output must go to the execution directory so it can be collected. A warning names the ignored variable at configuration load. Every other `env` entry, including `KOKKOS_TOOLS_LIBS`, is exported as given.

### Setting `KOKKOS_TOOLS_LIBS`

The Kokkos Tools PAPI connector is loaded by Kokkos through `KOKKOS_TOOLS_LIBS`. There are two ways to set it:

1. **In the probe:** `probes.papi.env.KOKKOS_TOOLS_LIBS`. IOPS exports it from `__iops_runtime_papi.sh`.
2. **In your script:** an `export KOKKOS_TOOLS_LIBS=...` line (or `module load`) in the script body.

If both are present, **your script wins**: the probe script is sourced first, so a later `export` in the script body overrides it. A value already present in the submission environment is overridden by the probe value or by your script, if either sets it. When `KOKKOS_TOOLS_LIBS` is already set in the submission environment, IOPS warns about it and shows the value, so you can check which one is in effect.

### Region names written by the connector

The official Kokkos Tools PAPI connector measures every Kokkos event and prefixes each name with its type:

| In the application | Name in the PAPI output | Name in IOPS |
|--------------------|-------------------------|--------------|
| profile region `TimeLoop` | `kokkosp_profile_region:TimeLoop` | `TimeLoop` |
| kernel `HyperbolicUpdate::flux` | `kokkosp_parallel_for:HyperbolicUpdate::flux` (also `_reduce`, `_scan`) | unchanged |
| any deep copy | `kokkosp_deep_copy` | unchanged |
| profile section `IO`, id 3 | `IO:3` | unchanged |

IOPS removes the `kokkosp_profile_region:` prefix, so a profile region has the same name whichever writes it: the official connector, a connector that writes bare region names, or `PAPI_hl_region_begin` markers in the code. `regions: [TimeLoop]` and the metric `papi_timeloop_tot_cyc` therefore work with all of them. Kernels, copies and sections keep the name the connector gave them: select a kernel with its full name, for example `regions: ["kokkosp_parallel_for:HyperbolicUpdate::flux"]`, which gives `papi_kokkosp_parallel_for_hyperbolicupdate__flux_tot_cyc`.

If one rank file has both `TimeLoop` and `kokkosp_profile_region:TimeLoop` (PAPI markers in the code and the connector at the same time), they are two measurements of the same region and are not merged: the prefixed one keeps its full name.

Without `regions`, every kernel becomes a set of metrics: on Dyablo, the official connector reports about 140 distinct names. Set `regions` to the profile regions you need.

---

## Using `{{ papi.env }}`

Sourcing the script covers the common case: the variables are exported in the same shell as your command. When a launcher does not forward the environment, use the template variable `{{ papi.env }}` in your command. It expands to the same variables as space-separated, shell-quoted `KEY=value` pairs, so all of these work:

```yaml
scripts:
  - name: app
    submit: "sbatch"
    script_template: |
      #!/bin/bash
      #SBATCH --nodes={{ nodes }}

      {{ papi.env }} ./app
      # or
      env {{ papi.env }} ./app
      # or, when srun does not export the environment
      srun --export=NONE env {{ papi.env }} ./app
```

`{{ papi.env }}` is defined whenever the `papi:` block is present. When the probe is disabled (`enabled: false`), it expands to an empty string, so `{{ papi.env }} ./app` still runs, without the PAPI variables. Because it would be shadowed, **a variable named `papi` is rejected** at configuration load whenever the `papi:` block is present, enabled or not. Rename the variable or remove the block.

---

## Events as Templates

Each entry of `events` is rendered as a Jinja2 template for each test, with the test's variables. This lets a sweep choose the counters:

```yaml
vars:
  energy_event:
    type: str
    sweep:
      mode: list
      values: ["rapl:::PACKAGE_ENERGY:PACKAGE0", "PAPI_TOT_INS"]

benchmark:
  probes:
    papi:
      events:
        - PAPI_TOT_CYC
        - "{{ energy_event }}"
```

Each rendered event must be a single, non-empty event name. If an event renders to a value that contains a comma, or to an empty string, the run stops with an error that names the event. A variable can contain one event only. (The variable name `papi` is reserved, see above.)

---

## Metrics

Metrics are built from **every numeric key** PAPI writes for a region, not only from the events you configured. This gives, for each region, the events themselves plus PAPI's own `cycles` and `real_time_nsec` (the per-region time), so both are always present.

| Metric | Meaning |
|--------|---------|
| `papi_<region>_<event>` | Event value, combined over ranks with `aggregate` |
| `papi_<region>_count` | Number of instances of the region (max over ranks) |
| `papi_<region>_cycles`, `papi_<region>_real_time_nsec` | PAPI's own per-region values |
| `papi_ranks_reported` | Number of valid rank files read |

### Naming

The region and the event are lowercased, a leading `PAPI_` is dropped from the event, and every character other than letters, digits and `_` becomes `_`.

| Region | PAPI key | Metric |
|--------|----------|--------|
| `TimeLoop` | `PAPI_TOT_CYC` | `papi_timeloop_tot_cyc` |
| `TimeLoop` | `cycles` | `papi_timeloop_cycles` |
| `TimeLoop` | `real_time_nsec` | `papi_timeloop_real_time_nsec` |
| `TimeLoop` | `rapl:::PACKAGE_ENERGY:PACKAGE0` | `papi_timeloop_rapl___package_energy_package0` |
| `TimeLoop` | `nvml::::power` | `papi_timeloop_nvml____power` |

Each `:` becomes `_`, so `rapl:::PACKAGE_ENERGY:PACKAGE0` contains three underscores after `rapl`.

Before sanitizing, a profile region written by the official Kokkos Tools connector loses its `kokkosp_profile_region:` prefix (see [Region names written by the connector](#region-names-written-by-the-connector)).

If two names sanitize to the same metric (regions `Time Loop` and `time-loop`, say), **the first wins**, a warning names what was dropped, and the values are never summed together.

### Short event names

Derived names can be long and depend on the hardware: the NVML energy event gives `papi_timeloop_nvml___nvidia_a100_pcie_40gb_device_0_total_energy_consumption` on an A100 and a different name on a V100. Write `events` as a mapping to choose the event part of the metric name yourself:

```yaml
probes:
  papi:
    events:
      gpu_energy: "nvml:::NVIDIA_A100-PCIE-40GB:device_0:total_energy_consumption"
      ins: PAPI_TOT_INS
```

| Region | PAPI event | Metric |
|--------|------------|--------|
| `TimeLoop` | `nvml:::NVIDIA_A100-PCIE-40GB:device_0:total_energy_consumption` | `papi_timeloop_gpu_energy` |
| `TimeLoop` | `PAPI_TOT_INS` | `papi_timeloop_ins` |

The metric name then stays the same when only the event string changes, so plots and a Bayesian `objective_metric` keep working on other hardware.

- A short name must match `[a-z][a-z0-9_]*`. `count` is not allowed, because `papi_<region>_count` is the region's instance count.
- An event may appear only once, and a spec uses either the list form or the mapping form.
- PAPI still receives the full event names in `PAPI_EVENTS`, and the [raw per-rank CSV](#raw-per-rank-values) keeps them.
- The match between a short name and PAPI's output ignores a `=instant` qualifier.
- PAPI's own keys (`cycles`, `real_time_nsec`) and keys without a short name keep their derived names. A short name that collides with another metric follows the first-wins rule above.

### What is collected, and when

- Collection happens only for tests that **SUCCEEDED**.
- Only `<PAPI_OUTPUT_DIRECTORY>/papi_hl_output/` is read. PAPI renames an existing folder to `papi_hl_output-<timestamp>` instead of overwriting it (for example when a test is rerun in the same directory); those older folders are ignored so data is never counted twice.
- If a successful test produced no PAPI output, a warning is logged that points at `KOKKOS_TOOLS_LIBS` and the sourced PAPI script, and **no empty values are recorded**.
- The metric names are registered in `__iops_run_metadata.json`, for executed and cached tests alike.
- With `--use-cache`, a cached result is reused only if it was recorded by the probe with the same rendered `events` and the same [short names](#short-event-names). A result cached without the probe, with other events, or with other short names (so other metric names) is treated as a cache miss and the test runs again.
- Rank files are read one at a time, and the raw JSON of a file is released before the next one is read. The per-rank totals (one value per rank, region and event) are kept until the test is done, to write the [raw per-rank CSV](#raw-per-rank-values), so memory grows with the number of ranks times regions times events, but not with the size of the JSON files.

---

## Raw Per-Rank Values

For each repetition IOPS writes `__iops_papi_counts.csv` in the execution directory:

```text
rank,region,event,value
0,TimeLoop,PAPI_TOT_CYC,1234567
0,TimeLoop,PAPI_TOT_INS,987654
0,TimeLoop,count,1
```

- Names are **raw** (as PAPI wrote them, not sanitized).
- Counter values are summed over threads and instances within the rank; instantaneous events (`=instant`) are their mean over the instances.
- Regions filtered out by `regions` are still included.
- The number of instances of each region is written as a row with `event` equal to `count`.

Use it to look at per-rank imbalance, which the combined metrics hide.

---

## Cost and Accuracy

Reading counters at every region boundary is not free, and the cost depends strongly on the component. The measurements below come from Dyablo (double Mach, `levelmin` 7), with the Kokkos Tools PAPI connector. A run measures about 481,000 regions.

| Counters | Time loop, without then with counters | Per region |
|----------|----------------------------------------|------------|
| CPU (`PAPI_TOT_INS`, `PAPI_TOT_CYC`) | 17.8 s to 24.9 s | about 15 microseconds |
| NVML energy and power | 12.7 s to 859 s | about 1.8 milliseconds (more than 100 times the CPU cost) |

The two rows are separate measurements, each against its own baseline.

Consequences:

- Instrument coarse regions. Counting NVML on hundreds of thousands of tiny regions can multiply the run time.
- Compare against a run without the probe before trusting timings measured with it. The probe's own overhead is included in the measured values.
- Use `regions` to limit what becomes a metric, but note that it does not reduce what PAPI reads. The official Kokkos Tools connector reads the counters around every kernel and copy, whatever `regions` says: the 481,000 regions above are mostly kernels. With NVML events, that overhead makes it unusable for energy today; measuring only selected regions needs a connector that filters them.

### NVML update interval

The NVML energy counter updates every 20 ms on V100 and about 100 ms on H100, A100 and T4. A region shorter than the update interval reads either 0 or the whole step that happened to complete inside it. Energy attributed to short regions is therefore not meaningful; aggregate over a longer region instead.

---

## GPU Components

Only NVIDIA GPUs have been tested so far (T4 and V100 on Grid'5000, during the prototype). The other components are listed because PAPI supports them, not because they are verified.

A GPU component may need to find its runtime library. Set the path with `probes.papi.env`, or make it visible with `LD_LIBRARY_PATH`:

| Component | Variables |
|-----------|-----------|
| `nvml` | `PAPI_NVML_MAIN`, or `LD_LIBRARY_PATH` |
| `cuda` | `PAPI_CUDA_ROOT` (or `PAPI_CUDA_CUPTI`, `PAPI_CUDA_RUNTIME`), or `LD_LIBRARY_PATH` |
| `rocp_sdk` | `PAPI_ROCP_SDK_ROOT` or `PAPI_ROCP_SDK_LIB` |
| `amd_smi` | `PAPI_AMDSMI_ROOT`, or `LD_LIBRARY_PATH` |

```yaml
papi:
  events: ["nvml:::Tesla_V100-SXM2-16GB:device_0:power"]
  env:
    KOKKOS_TOOLS_LIBS: /opt/kokkos-tools/lib/libkp_papi_connector.so
    PAPI_NVML_MAIN: /usr/lib/x86_64-linux-gnu/libnvidia-ml.so
```

These PAPI tools show what a node supports:

| Tool | Use |
|------|-----|
| `papi_component_avail` | Components compiled in, and whether each is active |
| `papi_avail` | Preset events (`PAPI_TOT_INS`, ...) |
| `papi_native_avail` | Native events of every active component |
| `papi_command_line EVENT` | Try an event on its own |

---

## Pre-flight Checks

IOPS never turns the probe off on its own. When it can tell before the run that counters would not be collected, the run does not start. To run without counters, set `probes.papi.enabled: false` yourself.

A script that is not bash-compatible (a `#!/bin/sh` shebang, for example) is a configuration error on every executor, reported by `iops check` and `iops run`: the probe is sourced into each script, so such a script would run without it.

The other checks run before the first test, where IOPS runs.

| Check | Result |
|-------|--------|
| `papi_avail` not found in `PATH` | Local: failure. Slurm: informational message only (compute nodes may provide it) |
| An event is unknown to both `papi_avail -e` and `papi_native_avail -e` | Failure. Templated events (containing `{{` or `{%`) are skipped, they can only be checked after rendering. Only the part before `=` is checked, so `PAPI_TOT_INS=instant` checks `PAPI_TOT_INS` |
| `env.KOKKOS_TOOLS_LIBS` is a literal path that does not exist | Failure |
| `KOKKOS_TOOLS_LIBS` already set in the environment | Warning only |
| `/proc/sys/kernel/perf_event_paranoid` is greater than 2 (local only) | Warning only: hardware counters are probably unavailable to unprivileged users |

With `executor: local` the tests run on the same machine as the check, so a **failure** means no counters would be collected: IOPS stops before any test starts, lists every failure in one error, and exits with status 1. This avoids a campaign that runs to the end without counters. Fix the PAPI setup, or set `probes.papi.enabled: false` to run without counters. On **Slurm** the check runs on the submission host, which may have no PAPI module loaded and no GPU, so failures are only warnings and the probe stays enabled so the compute nodes still collect. If you do not want the probe on Slurm, set `probes.papi.enabled: false`, which also silences these warnings.

### First-test check

Some problems only show up when the application runs: PAPI missing on the compute nodes, an event PAPI cannot add (PAPI-HL drops it and counts the others), a region name that does not match. So IOPS also checks the **first test that runs and succeeds**, on every executor. The run stops when that test has:

- no rank files in `__iops_papi/papi_hl_output`, or none that can be read;
- an event from `events` that no rank reported;
- a region from `regions` that no rank reported;
- with `search_method: bayesian`, no value for `objective_metric`.

The error lists every problem and the test folder. The test is saved, the remaining tests are not run, jobs already submitted to Slurm are cancelled, and `iops run` exits with status 1 (hook outcome `missing_results`). Cache hits and failed tests do not count: the check waits for a test that actually ran and succeeded. Fix the setup, or set `probes.papi.enabled: false` to run without counters.

---

## Report and Bayesian Search

### Report

When the PAPI probe recorded metrics, the HTML report has a **Hardware Counters** section with the min, mean and max of each metric across executions. A parser metric that happens to be named `papi_*` does not count. Control it with:

```yaml
reporting:
  sections:
    hardware_counters: true   # default: true
```

PAPI metrics can be used in `reporting.metrics` for custom plots like any other metric. They are not shown in the standard benchmark sections when parser metrics exist. For a run **without parser metrics** (a script with no `parser:`), a few PAPI metrics stand in for the benchmark metrics so the report can still be built: the Bayesian `objective_metric` if it is a PAPI metric, every per-region time `papi_<region>_real_time_nsec`, and `papi_ranks_reported`. If none of these exist, all PAPI metrics are used. Every PAPI metric is still listed in the Hardware Counters section.

### Bayesian search

`bayesian_config.objective_metric` may be a `papi_*` metric. When `regions` is set, the metric must belong to one of the configured regions (or be `papi_ranks_reported`).

```yaml
benchmark:
  search_method: bayesian
  bayesian_config:
    objective_metric: papi_timeloop_rapl___package_energy_package0
    objective: minimize
  probes:
    papi:
      events: ["rapl:::PACKAGE_ENERGY:PACKAGE0"]
      regions: [TimeLoop]
```

---

## Tested PAPI Versions

The reader is tested against PAPI high-level rank files stored in `tests/fixtures/papi/<version>/`. The current fixture reproduces the sample output shown on the PAPI-HL wiki (PAPI 6.0.0.1 format). It is sample output, not output of a tested PAPI install.

The unit tests do not need PAPI installed.

---

## Troubleshooting

**"PAPI probe: counters cannot be collected on this machine: papi_avail not found in PATH"**
PAPI is not installed, or its module is not loaded in the environment where IOPS runs. With `executor: local` the run stops. Load the module or add PAPI's `bin` to `PATH`. On Slurm this is only informational; make sure the module is loaded in your script on the compute nodes.

**"benchmark.probes.papi requires bash, but script(s) [...] use a non-bash shebang"**
The probe is a bash script sourced at the top of each of your scripts. Change the shebang to `#!/bin/bash`, or set `probes.papi.enabled: false`.

**"The first test that ran (...) did not produce the results the configuration asked for"**
The [first-test check](#first-test-check) stopped the run. Each listed problem says what is missing. For "no rank files", look at the test's `stderr` for PAPI-HL messages and check that PAPI is loaded in the job script. For an event that "was not counted", run `papi_avail -e EVENT` on a compute node.

**"event(s) unknown to papi_avail and papi_native_avail"**
The event name is misspelled or its component is not active. Run `papi_component_avail` and check that the component is not listed as disabled, then look for the event with `papi_avail` and `papi_native_avail`. Test it with `papi_command_line EVENT`. An inactive component usually needs a library path, see [GPU Components](#gpu-components) (for example `PAPI_NVML_MAIN` for `nvml`).

**"perf_event_paranoid is N (> 2)"**
The kernel restricts hardware counters to privileged users. Ask your administrator to lower `/proc/sys/kernel/perf_event_paranoid`, or use components that do not need it (RAPL and NVML have their own requirements). On a cluster, check on a compute node: the value may differ from the login node.

**"env.KOKKOS_TOOLS_LIBS file does not exist"**
The path to the connector library is wrong, or the file exists only on the compute nodes (on Slurm the check is only a warning).

**"No PAPI output found in ...papi_hl_output"**
The test succeeded but no rank file was written. Check, in order: that `KOKKOS_TOOLS_LIBS` points at the Kokkos Tools PAPI connector, that the application actually ran with the PAPI variables (the script is sourced in your shell; with `srun --export=NONE` or a container, use [`{{ papi.env }}`](#using--papi-env-)), and that the application defines regions.

**PAPI is not visible inside a container**
The container does not see the host's PAPI, the connector or the PAPI libraries. Bind-mount them and pass the variables explicitly, for example by bind-mounting `/opt/papi` and the Kokkos Tools directory, and forwarding the variables with `{{ papi.env }}` on the command that starts the container. The perf counters also need the host kernel setting above to allow access from inside the container.

**Energy is 0 or jumps in short regions**
The NVML counter updates every 20 to 100 ms, see [NVML update interval](#nvml-update-interval).

**"skipping invalid rank file"**
A rank file is truncated or not valid JSON (a killed rank, or a full disk or quota). It is left out of the metrics, and `papi_ranks_reported` is lower than the number of ranks.

**"region '...' from probes.papi.regions was not reported by any rank"**
No rank file contains that region, even after [sanitizing](#naming) the names. Compare with the regions listed in the warning (or in `__iops_papi_counts.csv`) and fix the name in `regions`.

**"maps to metric names already in use"**
Two regions or events sanitize to the same metric name. The first is kept. Rename one of the regions.

**Run is much slower with the probe**
See [Cost and Accuracy](#cost-and-accuracy): reduce the number of measured regions or drop the NVML events.
