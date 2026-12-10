"""Tests for the PAPI hardware-counter probe (no PAPI install needed)."""

import logging

import pytest
import yaml

from conftest import load_config
from iops.config.models import ConfigValidationError
from iops.config.models import papi_active


def _load(sample_config_dict, tmp_path, papi="__absent__", bayesian_objective=None):
    if papi != "__absent__":
        sample_config_dict["benchmark"]["probes"] = {"papi": papi}
    if bayesian_objective:
        b = sample_config_dict["benchmark"]
        b["search_method"] = "bayesian"
        b["bayesian_config"] = {
            "objective_metric": bayesian_objective,
            "objective": "maximize",
            "n_initial_points": 2,
            "n_iterations": 5,
        }
    config_file = tmp_path / "test_config.yaml"
    with open(config_file, "w") as f:
        yaml.dump(sample_config_dict, f)
    return load_config(config_file)


@pytest.fixture
def skopt_present(monkeypatch):
    """Config validation only checks that scikit-optimize is importable."""
    import iops.config.loader as loader_module
    monkeypatch.setattr(loader_module, "SKOPT_AVAILABLE", True)


class TestPapiConfig:
    def test_papi_absent_is_none(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path)
        assert cfg.benchmark.probes.papi is None
        assert papi_active(cfg.benchmark.probes) is False

    def test_papi_minimal_defaults(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path, {"events": ["PAPI_TOT_INS"]})
        papi = cfg.benchmark.probes.papi
        assert papi.events == ["PAPI_TOT_INS"]
        assert papi.enabled is True
        assert papi.env == {}
        assert papi.regions is None
        assert papi.aggregate == "sum"
        assert papi_active(cfg.benchmark.probes) is True

    def test_papi_enabled_false_keeps_section(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path, {"enabled": False, "events": ["PAPI_TOT_INS"]})
        assert cfg.benchmark.probes.papi is not None
        assert papi_active(cfg.benchmark.probes) is False

    @pytest.mark.parametrize("executor", ["local", "slurm"])
    def test_papi_non_bash_script_rejected(self, sample_config_dict, tmp_path, executor):
        sample_config_dict["benchmark"]["executor"] = executor
        sample_config_dict["scripts"][0]["script_template"] = "#!/bin/sh\necho hi\n"
        with pytest.raises(ConfigValidationError) as exc:
            _load(sample_config_dict, tmp_path, {"events": ["PAPI_TOT_INS"]})
        msg = str(exc.value)
        assert "requires bash" in msg
        assert sample_config_dict["scripts"][0]["name"] in msg
        assert "probes.papi.enabled: false" in msg

    def test_papi_non_bash_script_ok_when_disabled(self, sample_config_dict, tmp_path):
        sample_config_dict["scripts"][0]["script_template"] = "#!/bin/sh\necho hi\n"
        cfg = _load(sample_config_dict, tmp_path,
                    {"enabled": False, "events": ["PAPI_TOT_INS"]})
        assert papi_active(cfg.benchmark.probes) is False

    def test_papi_non_bash_script_reported_by_check(self, sample_config_dict, tmp_path):
        from iops.config.loader import validate_yaml_config
        sample_config_dict["benchmark"]["probes"] = {"papi": {"events": ["PAPI_TOT_INS"]}}
        sample_config_dict["scripts"][0]["script_template"] = "#!/bin/sh\necho hi\n"
        config_file = tmp_path / "check.yaml"
        config_file.write_text(yaml.dump(sample_config_dict))
        errors = validate_yaml_config(config_file)
        assert any("requires bash" in e for e in errors), errors

    def test_papi_null_is_absent(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path, None)
        assert cfg.benchmark.probes.papi is None

    def test_papi_unknown_key_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="bogus"):
            _load(sample_config_dict, tmp_path, {"events": ["PAPI_TOT_INS"], "bogus": 1})

    def test_papi_events_required(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="events"):
            _load(sample_config_dict, tmp_path, {"enabled": True})

    def test_papi_events_empty_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError):
            _load(sample_config_dict, tmp_path, {"events": []})

    def test_papi_event_blank_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError):
            _load(sample_config_dict, tmp_path, {"events": [""]})

    def test_papi_event_with_comma_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="comma"):
            _load(sample_config_dict, tmp_path, {"events": ["A,B"]})

    def test_papi_event_duplicate_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="more than once"):
            _load(sample_config_dict, tmp_path, {"events": ["PAPI_TOT_INS", "PAPI_TOT_INS"]})

    def test_papi_event_duplicate_instant_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="more than once"):
            _load(sample_config_dict, tmp_path, {"events": ["x:power", "x:power=instant"]})

    def test_papi_regions_empty_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="regions"):
            _load(sample_config_dict, tmp_path, {"events": ["A"], "regions": []})

    def test_papi_aggregate_invalid_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="aggregate"):
            _load(sample_config_dict, tmp_path, {"events": ["A"], "aggregate": "median"})

    @pytest.mark.parametrize("agg", ["sum", "mean", "max", "min"])
    def test_papi_aggregate_valid(self, sample_config_dict, tmp_path, agg):
        cfg = _load(sample_config_dict, tmp_path, {"events": ["A"], "aggregate": agg})
        assert cfg.benchmark.probes.papi.aggregate == agg

    def test_papi_env_values_stringified(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path, {"events": ["A"], "env": {"A": 1}})
        assert cfg.benchmark.probes.papi.env == {"A": "1"}

    @pytest.mark.parametrize("name", ["A B", "KOKKOS-TOOLS-LIBS", "X;cmd", "1ABC", ""])
    def test_papi_env_invalid_name_rejected(self, sample_config_dict, tmp_path, name):
        with pytest.raises(ConfigValidationError, match="env") as exc:
            _load(sample_config_dict, tmp_path, {"events": ["A"], "env": {name: "x"}})
        assert repr(name) in str(exc.value)

    def test_papi_env_null_value_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="MY_VAR"):
            _load(sample_config_dict, tmp_path, {"events": ["A"], "env": {"MY_VAR": None}})

    def test_papi_env_bool_values_lowercase(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path,
                    {"events": ["A"], "env": {"T": True, "F": False, "_X1": 1.5}})
        assert cfg.benchmark.probes.papi.env == {"T": "true", "F": "false", "_X1": "1.5"}

    def test_papi_env_ignored_vars_warn(self, sample_config_dict, tmp_path, caplog):
        env = {"PAPI_EVENTS": "X", "PAPI_OUTPUT_DIRECTORY": "/tmp/x", "KOKKOS_TOOLS_LIBS": "lib.so"}
        with caplog.at_level(logging.WARNING):
            cfg = _load(sample_config_dict, tmp_path, {"events": ["A"], "env": env})
        assert cfg.benchmark.probes.papi.env == {"KOKKOS_TOOLS_LIBS": "lib.so"}
        for name in ("PAPI_EVENTS", "PAPI_OUTPUT_DIRECTORY"):
            assert len([r for r in caplog.records
                        if r.levelno == logging.WARNING and name in r.getMessage()]) == 1

    def test_objective_metric_papi_accepted(self, sample_config_dict, tmp_path, skopt_present):
        cfg = _load(sample_config_dict, tmp_path, {"events": ["PAPI_TOT_CYC"]},
                    bayesian_objective="papi_timeloop_tot_cyc")
        assert cfg.benchmark.bayesian_config.objective_metric == "papi_timeloop_tot_cyc"

    def test_objective_metric_papi_in_configured_region_accepted(self, sample_config_dict, tmp_path, skopt_present):
        _load(sample_config_dict, tmp_path, {"events": ["A"], "regions": ["Time Loop"]},
              bayesian_objective="papi_time_loop_tot_cyc")

    def test_objective_metric_papi_rejected_outside_regions(self, sample_config_dict, tmp_path, skopt_present):
        with pytest.raises(ConfigValidationError, match="objective_metric"):
            _load(sample_config_dict, tmp_path, {"events": ["A"], "regions": ["solve"]},
                  bayesian_objective="papi_timeloop_tot_cyc")

    def test_objective_metric_papi_rejected_when_disabled(self, sample_config_dict, tmp_path, skopt_present):
        with pytest.raises(ConfigValidationError, match="objective_metric"):
            _load(sample_config_dict, tmp_path, {"enabled": False, "events": ["A"]},
                  bayesian_objective="papi_x")


# ---------------------------------------------------------------------------
# Naming and rank-file reader
# ---------------------------------------------------------------------------

import json
from pathlib import Path

from iops.papi.naming import metric_name
from iops.papi.reader import HL_SUBDIR, collect_papi, read_rank_file

FIXTURES = Path(__file__).parent / "fixtures" / "papi"
_LOG = logging.getLogger("test_papi_reader")


def write_rank(papi_dir, rank, threads, subdir=HL_SUBDIR, event_definitions=None):
    """threads: {tid: [(region_name, {event: value}), ...]}"""
    out = Path(papi_dir) / subdir
    out.mkdir(parents=True, exist_ok=True)
    data = {"papi_version": "7.0.0", "threads": {}}
    if event_definitions is not None:
        data["event_definitions"] = event_definitions
    rid = 0
    for tid, regions in threads.items():
        entry = {}
        for name, events in regions:
            entry[str(rid)] = {"name": name, "parent_region_id": "-1", **events}
            rid += 1
        data["threads"][str(tid)] = {"regions": entry}
    path = out / f"rank_{rank}.json"
    path.write_text(json.dumps(data))
    return path


class TestPapiNaming:
    @pytest.mark.parametrize(
        "region,event,expected",
        [
            ("TimeLoop", "PAPI_TOT_CYC", "papi_timeloop_tot_cyc"),
            ("TimeLoop", "rapl:::PACKAGE_ENERGY:PACKAGE0",
             "papi_timeloop_rapl___package_energy_package0"),
            ("a b", "nvml:::Tesla_V100-PCIE-32GB:device_0:power",
             "papi_a_b_nvml___tesla_v100_pcie_32gb_device_0_power"),
            ("x", "cycles", "papi_x_cycles"),
        ],
    )
    def test_metric_name(self, region, event, expected):
        assert metric_name(region, event) == expected


class TestPapiReader:
    def test_instances_summed_per_region(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"PAPI_TOT_CYC": v})
                                     for v in ("10", "20", "30")]})
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_timeloop_tot_cyc"] == 60
        assert res.metrics["papi_timeloop_count"] == 3
        assert res.metrics["papi_ranks_reported"] == 1

    def test_threads_summed_count_is_max(self, tmp_path):
        write_rank(tmp_path, 0, {
            0: [("R", {"PAPI_TOT_CYC": "5"}), ("R", {"PAPI_TOT_CYC": "5"})],
            1: [("R", {"PAPI_TOT_CYC": "7"})],
        })
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_r_tot_cyc"] == 17
        assert res.metrics["papi_r_count"] == 2

    def test_ranks_summed_by_default(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "60"})]})
        write_rank(tmp_path, 1, {0: [("R", {"PAPI_TOT_CYC": "40"})]})
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_r_tot_cyc"] == 100
        assert res.metrics["papi_r_count"] == 1
        assert res.ranks_reported == 2

    def test_regions_filter(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"PAPI_TOT_CYC": "1"}),
                                     ("init", {"PAPI_TOT_CYC": "2"})]})
        res = collect_papi(tmp_path, ["TimeLoop"], "sum", _LOG)
        assert "papi_timeloop_tot_cyc" in res.metrics
        assert not any(k.startswith("papi_init_") for k in res.metrics)

    def test_regions_filter_matches_sanitized_names(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"PAPI_TOT_CYC": "1"}),
                                     ("init", {"PAPI_TOT_CYC": "2"})]})
        with caplog.at_level(logging.WARNING, logger=_LOG.name):
            res = collect_papi(tmp_path, ["timeloop"], "sum", _LOG)
        assert res.metrics["papi_timeloop_tot_cyc"] == 1
        assert not any(k.startswith("papi_init_") for k in res.metrics)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_unmatched_region_warns_once(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"PAPI_TOT_CYC": "1"})]})
        write_rank(tmp_path, 1, {0: [("TimeLoop", {"PAPI_TOT_CYC": "1"})]})
        with caplog.at_level(logging.WARNING, logger=_LOG.name):
            res = collect_papi(tmp_path, ["TimeLoop", "nope"], "sum", _LOG)
        assert "papi_timeloop_tot_cyc" in res.metrics
        warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warns) == 1
        assert "'nope'" in warns[0] and "TimeLoop" in warns[0]

    def test_non_numeric_value_skipped(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "3", "x": "n/a"})]})
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert "papi_r_x" not in res.metrics
        assert res.metrics["papi_r_tot_cyc"] == 3

    def test_no_rank_files_returns_none(self, tmp_path):
        assert collect_papi(tmp_path, None, "sum", _LOG) is None
        (tmp_path / HL_SUBDIR).mkdir()
        assert collect_papi(tmp_path, None, "sum", _LOG) is None

    @pytest.mark.parametrize(
        "fixture_dir",
        sorted(p for p in FIXTURES.iterdir() if p.is_dir()),
        ids=lambda p: p.name,
    )
    def test_real_fixture_parses(self, fixture_dir, tmp_path):
        out = tmp_path / HL_SUBDIR
        out.mkdir()
        files = sorted(fixture_dir.glob("rank_*.json"))
        assert files
        for f in files:
            (out / f.name).write_bytes(f.read_bytes())
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert len(res.metrics) >= 1
        assert res.ranks_reported == len(files)

    def test_wiki_fixture_values(self):
        rd = read_rank_file(FIXTURES / "6.0.0.1-wiki" / "rank_720050.json")
        assert rd.rank == "720050"
        assert rd.totals["computation"]["PAPI_TOT_CYC"] == 17624197693
        assert rd.counts["computation"] == 1

    def test_invalid_rank_file_is_skipped(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "5"})]})
        bad = tmp_path / HL_SUBDIR / "rank_1.json"
        bad.write_text('{"threads": {')
        with caplog.at_level(logging.WARNING, logger="test_papi_reader"):
            res = collect_papi(tmp_path, None, "sum", logging.getLogger("test_papi_reader"))
        assert res.metrics["papi_r_tot_cyc"] == 5
        assert res.ranks_reported == 1
        assert res.skipped_files == [bad]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "rank_1.json" in warnings[0].getMessage()

    def test_only_current_output_dir_is_read(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "5"})]})
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "100"})]},
                   subdir=HL_SUBDIR + "-2026-01-01-00-00-00")
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_r_tot_cyc"] == 5
        assert res.ranks_reported == 1

    def test_sanitized_name_collision_warns_and_keeps_first(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("time-loop", {"PAPI_TOT_CYC": "9"}),
                                     ("Time Loop", {"PAPI_TOT_CYC": "4"})]})
        with caplog.at_level(logging.WARNING, logger="test_papi_reader"):
            res = collect_papi(tmp_path, None, "sum", logging.getLogger("test_papi_reader"))
        # sorted order: "Time Loop" < "time-loop"
        assert res.metrics["papi_time_loop_tot_cyc"] == 4
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1


class TestPapiAggregate:
    def _two_ranks(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "60"})]})
        write_rank(tmp_path, 1, {0: [("R", {"PAPI_TOT_CYC": "40"})]})

    @pytest.mark.parametrize(
        "agg,expected", [("sum", 100), ("mean", 50), ("max", 60), ("min", 40)]
    )
    def test_reductions(self, tmp_path, agg, expected):
        self._two_ranks(tmp_path)
        res = collect_papi(tmp_path, None, agg, _LOG)
        assert res.metrics["papi_r_tot_cyc"] == expected

    @pytest.mark.parametrize("agg", ["sum", "mean", "max", "min"])
    def test_count_is_max_whatever_aggregate(self, tmp_path, agg):
        for rank in (0, 1):
            write_rank(tmp_path, rank, {0: [("timeloop", {"PAPI_TOT_CYC": "1"})] * 3})
        res = collect_papi(tmp_path, None, agg, _LOG)
        assert res.metrics["papi_timeloop_count"] == 3

    def test_ranks_reported(self, tmp_path):
        for rank in range(3):
            write_rank(tmp_path, rank, {0: [("R", {"PAPI_TOT_CYC": "1"})]})
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_ranks_reported"] == 3

    def test_mean_over_ranks_that_report_region(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("R", {"PAPI_TOT_CYC": "60"})]})
        write_rank(tmp_path, 1, {0: [("other", {"PAPI_TOT_CYC": "1"})]})
        res = collect_papi(tmp_path, None, "mean", _LOG)
        assert res.metrics["papi_r_tot_cyc"] == 60
        assert res.metrics["papi_ranks_reported"] == 2

    def test_cross_boundary_collision_warns_and_keeps_first(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("a", {"b_c": "1"}), ("a_b", {"c": "2"})]})
        with caplog.at_level(logging.WARNING, logger="test_papi_reader"):
            res = collect_papi(tmp_path, None, "sum", logging.getLogger("test_papi_reader"))
        assert res.metrics["papi_a_b_c"] == 1
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "papi_a_b_c" in msg and "'a'" in msg and "'a_b'" in msg

    def test_event_named_count_does_not_overwrite_count(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("R", {"count": "99", "PAPI_TOT_CYC": "1"})] * 2})
        with caplog.at_level(logging.WARNING, logger="test_papi_reader"):
            res = collect_papi(tmp_path, None, "sum", logging.getLogger("test_papi_reader"))
        assert res.metrics["papi_r_count"] == 2
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_region_cannot_clobber_ranks_reported(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("ranks", {"reported": "7"})]})
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_ranks_reported"] == 1


# ---------------------------------------------------------------------------
# Task 3: runtime script, env builder, {{ papi.env }}
# ---------------------------------------------------------------------------

import subprocess

SHEBANG_SCRIPT = "#!/bin/bash\n#SBATCH -N 1\n#SBATCH -t 10\n\necho hi\n"
PAPI_BLOCK = {
    "events": ["PAPI_TOT_INS", "nvml::::power"],
    "env": {"KOKKOS_TOOLS_LIBS": "/x/kp.so"},
}


def _planner(sample_config_dict, tmp_path, papi="__absent__", **probes):
    sample_config_dict["benchmark"]["probes"] = dict(probes)
    if papi != "__absent__":
        sample_config_dict["benchmark"]["probes"]["papi"] = papi
    config_file = tmp_path / "test_config.yaml"
    with open(config_file, "w") as f:
        yaml.dump(sample_config_dict, f)
    from iops.execution.planner import BasePlanner
    return BasePlanner.build(load_config(config_file))


def _source_env(script_path, extra=""):
    out = subprocess.run(
        ["bash", "-c", f'source "{script_path}"; {extra} env'],
        capture_output=True, text=True, check=True,
    ).stdout
    return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)


class TestPapiInjection:
    def _cfg(self, **env):
        from iops.config.models import PapiProbeConfig
        return PapiProbeConfig(events=["PAPI_TOT_INS", "nvml::::power"],
                               env={"KOKKOS_TOOLS_LIBS": "/x/kp.so", **env})

    def _script(self, tmp_path, **env):
        from iops.papi.env import build_papi_env, render_runtime_script
        env_map = build_papi_env(self._cfg(**env), tmp_path, self._cfg().events)
        path = tmp_path / "rt.sh"
        path.write_text(render_runtime_script(env_map))
        return path

    def test_runtime_script_exports(self, tmp_path):
        path = self._script(tmp_path)
        env = _source_env(path)
        assert env["PAPI_EVENTS"] == "PAPI_TOT_INS,nvml::::power"
        assert env["PAPI_OUTPUT_DIRECTORY"] == f"{tmp_path}/__iops_papi"
        assert env["PAPI_HL_VERBOSE"] == "1"
        assert env["KOKKOS_TOOLS_LIBS"] == "/x/kp.so"
        assert (tmp_path / "__iops_papi").is_dir()

    def test_value_with_spaces_quoted(self, tmp_path):
        path = self._script(tmp_path, MY_VAR="a b")
        assert _source_env(path)["MY_VAR"] == "a b"

    def test_injected_after_sbatch(self, sample_config_dict, tmp_path):
        planner = _planner(sample_config_dict, tmp_path, papi=PAPI_BLOCK)
        exec_dir = tmp_path / "exec_0001"
        exec_dir.mkdir()
        out = planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir)
        lines = out.split("\n")
        src = next(i for i, l in enumerate(lines)
                   if l.startswith(f'source "{exec_dir}/__iops_runtime_papi.sh"'))
        assert src > max(i for i, l in enumerate(lines) if l.startswith("#SBATCH"))
        assert src < lines.index("echo hi")
        assert (exec_dir / "__iops_runtime_papi.sh").exists()

    def test_no_papi_default_probes_writes_nothing(self, sample_config_dict, tmp_path):
        planner = _planner(sample_config_dict, tmp_path)
        exec_dir = tmp_path / "exec_0001"
        exec_dir.mkdir()
        out = planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir)
        assert "__iops_runtime_papi" not in out
        assert not (exec_dir / "__iops_runtime_papi.sh").exists()

    def test_no_papi_script_unchanged(self, sample_config_dict, tmp_path):
        planner = _planner(sample_config_dict, tmp_path, system_snapshot=False)
        exec_dir = tmp_path / "exec_0001"
        exec_dir.mkdir()
        assert planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir) == SHEBANG_SCRIPT
        assert not (exec_dir / "__iops_runtime_papi.sh").exists()

    def test_disabled_papi_writes_nothing(self, sample_config_dict, tmp_path):
        planner = _planner(sample_config_dict, tmp_path,
                           papi={**PAPI_BLOCK, "enabled": False}, system_snapshot=False)
        exec_dir = tmp_path / "exec_0001"
        exec_dir.mkdir()
        out = planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir)
        assert out == SHEBANG_SCRIPT
        assert not (exec_dir / "__iops_runtime_papi.sh").exists()

    def test_papi_only_probe_injects(self, sample_config_dict, tmp_path):
        planner = _planner(sample_config_dict, tmp_path, papi=PAPI_BLOCK,
                           system_snapshot=False)
        exec_dir = tmp_path / "exec_0001"
        exec_dir.mkdir()
        out = planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir)
        assert "__iops_runtime_papi.sh" in out

    def test_papi_env_template_value(self, sample_config_dict, tmp_path):
        from iops.execution.matrix import build_execution_matrix
        cfg = _load(sample_config_dict, tmp_path, papi=PAPI_BLOCK)
        kept, _ = build_execution_matrix(cfg)
        inst = kept[0]
        inst.execution_dir = tmp_path / "exec_0001"
        inst.command_template = "{{ papi.env }} ./app"
        cmd = inst.command
        assert cmd.startswith("PAPI_EVENTS=")
        assert "PAPI_OUTPUT_DIRECTORY=" in cmd
        assert cmd.endswith("./app")

    def test_user_script_value_wins(self, tmp_path):
        path = self._script(tmp_path)
        env = _source_env(path, extra="export KOKKOS_TOOLS_LIBS=/user.so;")
        assert env["KOKKOS_TOOLS_LIBS"] == "/user.so"

    def test_var_named_papi_rejected_when_probe_enabled(self, sample_config_dict, tmp_path):
        sample_config_dict["vars"]["papi"] = {"type": "int", "sweep": {"mode": "list", "values": [1, 2]}}
        with pytest.raises(ConfigValidationError, match="papi"):
            _load(sample_config_dict, tmp_path, papi=PAPI_BLOCK)

    def test_var_named_papi_rejected_when_probe_disabled(self, sample_config_dict, tmp_path):
        sample_config_dict["vars"]["papi"] = {"type": "int", "sweep": {"mode": "list", "values": [1, 2]}}
        with pytest.raises(ConfigValidationError, match="papi"):
            _load(sample_config_dict, tmp_path, papi={**PAPI_BLOCK, "enabled": False})

    def test_disabled_probe_papi_env_is_empty(self, sample_config_dict, tmp_path):
        from iops.execution.matrix import build_execution_matrix
        cfg = _load(sample_config_dict, tmp_path, papi={**PAPI_BLOCK, "enabled": False})
        kept, _ = build_execution_matrix(cfg)
        inst = kept[0]
        inst.execution_dir = tmp_path / "exec_0001"
        inst.command_template = "{{ papi.env }} cmd"
        assert inst.command.strip() == "cmd"

    def test_papi_env_follows_enabled_at_render_time(self, sample_config_dict, tmp_path):
        # Pre-flight disables the probe on the shared config object after load.
        from iops.execution.matrix import build_execution_matrix
        cfg = _load(sample_config_dict, tmp_path, papi=PAPI_BLOCK)
        kept, _ = build_execution_matrix(cfg)
        inst = kept[0]
        inst.execution_dir = tmp_path / "exec_0001"
        inst.command_template = "{{ papi.env }} cmd"
        assert "PAPI_EVENTS=" in inst.command
        cfg.benchmark.probes.papi.enabled = False
        assert inst.command.strip() == "cmd"

    def test_papi_env_without_execution_dir(self, sample_config_dict, tmp_path):
        from iops.execution.matrix import build_execution_matrix
        cfg = _load(sample_config_dict, tmp_path, papi=PAPI_BLOCK)
        kept, _ = build_execution_matrix(cfg)
        inst = kept[0]
        inst.execution_dir = None
        inst.command_template = "{{ execution_dir }} {{ papi.env }} cmd"
        assert "PAPI_OUTPUT_DIRECTORY=None/__iops_papi" in inst.command

    def test_var_named_papi_loads_without_probe(self, sample_config_dict, tmp_path):
        sample_config_dict["vars"]["papi"] = {"type": "int", "sweep": {"mode": "list", "values": [1, 2]}}
        assert "papi" in _load(sample_config_dict, tmp_path).vars


# --------------------------------------------------------------------------- #
# Task 4: per-test collection
# --------------------------------------------------------------------------- #

from types import SimpleNamespace

from iops.papi.collect import store_papi_metrics
from iops.papi.env import PAPI_DIRNAME


def _coll_test(tmp_path, status="SUCCEEDED"):
    exec_dir = tmp_path / "exec_001"
    exec_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        execution_dir=exec_dir,
        metadata={"__executor_status": status, "metrics": {"bw": 1.5}},
        papi_events=lambda: ["PAPI_TOT_CYC"],
    )


def _probes(enabled=True):
    from iops.config.models import PapiProbeConfig
    return SimpleNamespace(papi=PapiProbeConfig(events=["PAPI_TOT_CYC"], enabled=enabled))


def _write_two_ranks(test):
    d = test.execution_dir / PAPI_DIRNAME
    for r in (0, 1):
        write_rank(d, r, {0: [("timeloop", {"PAPI_TOT_CYC": 30})]})


class TestPapiCollection:
    def test_metrics_merged_on_success(self, tmp_path):
        test = _coll_test(tmp_path)
        _write_two_ranks(test)
        store_papi_metrics(test, _probes(), logging.getLogger("t"))
        m = test.metadata["metrics"]
        assert m["papi_timeloop_tot_cyc"] == 60
        assert m["bw"] == 1.5
        assert test.metadata["__papi"]["ranks_reported"] == 2
        assert test.metadata["__papi"]["skipped_files"] == []
        assert test.metadata["__papi"]["events"] == ["PAPI_TOT_CYC"]

    def test_nothing_missing_when_all_reported(self, tmp_path):
        test = _coll_test(tmp_path)
        _write_two_ranks(test)
        store_papi_metrics(test, _probes(), logging.getLogger("t"))
        assert test.metadata["__papi"]["missing_events"] == []
        assert test.metadata["__papi"]["missing_regions"] == []

    def test_missing_events_and_regions_recorded(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        test = _coll_test(tmp_path)
        test.papi_events = lambda: ["PAPI_TOT_CYC", "PAPI_TOT_INS=instant"]
        _write_two_ranks(test)
        probes = SimpleNamespace(papi=PapiProbeConfig(
            events=["PAPI_TOT_CYC", "PAPI_TOT_INS=instant"],
            regions=["TimeLoop", "Solve"]))
        store_papi_metrics(test, probes, logging.getLogger("t"))
        assert test.metadata["__papi"]["missing_events"] == ["PAPI_TOT_INS=instant"]
        assert test.metadata["__papi"]["missing_regions"] == ["Solve"]

    def test_cache_entry_matches(self):
        from iops.papi.collect import cache_entry_matches
        test = SimpleNamespace(papi_events=lambda: ["PAPI_TOT_CYC"])
        good_m = {"papi_timeloop_tot_cyc": 1, "papi_ranks_reported": 2}
        good_md = {"__papi": {"events": ["PAPI_TOT_CYC"]}}
        assert cache_entry_matches(test, good_m, good_md) is True
        assert cache_entry_matches(test, good_m, {"__papi": {"events": ["PAPI_TOT_INS"]}}) is False
        assert cache_entry_matches(test, good_m, {"__papi": {"ranks_reported": 2}}) is False
        assert cache_entry_matches(test, good_m, {}) is False
        assert cache_entry_matches(test, {"bw": 1}, good_md) is False
        assert cache_entry_matches(test, None, None) is False

    def test_no_output_warns_and_adds_nothing(self, tmp_path, caplog):
        test = _coll_test(tmp_path)
        with caplog.at_level(logging.WARNING, logger="t"):
            store_papi_metrics(test, _probes(), logging.getLogger("t"))
        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warns) == 1 and "KOKKOS_TOOLS_LIBS" in warns[0].getMessage()
        assert test.metadata["metrics"] == {"bw": 1.5}
        assert "__papi" not in test.metadata

    def test_failed_test_not_collected(self, tmp_path, caplog):
        test = _coll_test(tmp_path, status="FAILED")
        _write_two_ranks(test)
        with caplog.at_level(logging.WARNING, logger="t"):
            store_papi_metrics(test, _probes(), logging.getLogger("t"))
        assert test.metadata["metrics"] == {"bw": 1.5}
        assert not caplog.records

    def test_probe_absent_noop(self, tmp_path):
        test = _coll_test(tmp_path)
        _write_two_ranks(test)
        before = {"__executor_status": "SUCCEEDED", "metrics": {"bw": 1.5}}
        store_papi_metrics(test, SimpleNamespace(papi=None), logging.getLogger("t"))
        store_papi_metrics(test, None, logging.getLogger("t"))
        store_papi_metrics(test, _probes(enabled=False), logging.getLogger("t"))
        assert test.metadata == before

    def test_papi_active_false_for_mock_probes(self):
        from unittest.mock import Mock
        assert papi_active(Mock()) is False
        assert papi_active(None) is False

    def test_reader_exception_logged_once(self, tmp_path, caplog, monkeypatch):
        test = _coll_test(tmp_path)
        import iops.papi.collect as c
        monkeypatch.setattr(c, "collect_papi", lambda *a, **k: 1 / 0)
        with caplog.at_level(logging.WARNING, logger="t"):
            store_papi_metrics(test, _probes(), logging.getLogger("t"))
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
        assert test.metadata["metrics"] == {"bw": 1.5}


# --------------------------------------------------------------------------- #
# Task 5: end-to-end with a fake application (local executor)
# --------------------------------------------------------------------------- #

import csv
import sys
from unittest.mock import Mock

from iops.cache import ExecutionCache
from iops.config.loader import SKOPT_AVAILABLE
from iops.execution.runner import IOPSRunner

FAKE_APP = Path(__file__).parent / "fixtures" / "papi" / "fake_papi_app.py"
RANKS, ITERS = 2, 3


class TestPapiEndToEnd:
    def _run(self, tmp_path, mode_args="", bayesian=False, env=None,
             events=("PAPI_TOT_CYC", "PAPI_TOT_INS"), papi_extra=None, bench_extra=None,
             command=None, use_cache=False, dry=False, preflight=False, results="results",
             objective="papi_timeloop_tot_cyc"):
        workdir = tmp_path / "workdir"
        workdir.mkdir(exist_ok=True)
        papi = None if events is None else {
            "events": list(events), "env": env or {}, **(papi_extra or {}),
        }
        cfg = {
            "benchmark": {
                "name": "papi e2e",
                "workdir": str(workdir),
                "executor": "local",
                "repetitions": 1,
                "random_seed": 42,
                "cache_file": str(tmp_path / "cache.db"),
                **({"probes": {"papi": papi}} if papi is not None else {}),
                **(bench_extra or {}),
            },
            "vars": {"size": {"type": "int",
                              "sweep": {"mode": "list", "values": [1, 2]}}},
            "command": {"template": command or (
                f"{sys.executable} {FAKE_APP} --ranks {RANKS} --iters {ITERS} "
                f"--value {{{{ size }}}} {mode_args}")},
            "scripts": [{
                "name": "app",
                "script_template": "#!/bin/bash\n{{ command.template }}\n",
            }],
            "output": {"sink": {"type": "csv",
                                "path": str(workdir / f"{results}.csv")}},
        }
        if bayesian:
            cfg["benchmark"]["search_method"] = "bayesian"
            cfg["benchmark"]["bayesian_config"] = {
                "objective_metric": objective,
                "objective": "maximize",
                "n_iterations": 3,
                "n_initial_points": 2,
            }
        config_file = tmp_path / "e2e.yaml"
        config_file.write_text(yaml.dump(cfg))
        config = load_config(config_file)
        if preflight:
            from iops.config.loader import check_papi_compatibility
            check_papi_compatibility(config, logging.getLogger("papi_e2e"))
        base = Path(config.benchmark.workdir).parent
        args = Mock()
        args.use_cache = use_cache
        args.cache_only = False
        args.fail_fast = False
        args.log_level = "INFO"
        args.max_core_hours = None
        args.config_file = None
        self.config = config
        self.runner = IOPSRunner(config, args)
        if dry:
            self.runner.run_dry()
            return []
        self.runner.run()
        with open(base / f"{results}.csv") as f:
            return list(csv.DictReader(f))

    def test_metrics_in_results_csv(self, tmp_path):
        rows = self._run(tmp_path)
        assert len(rows) == 2
        for row in rows:
            v = int(row["vars.size"])
            # ranks summed, instances summed within a rank
            assert float(row["metrics.papi_timeloop_tot_cyc"]) == v * ITERS * RANKS
            assert float(row["metrics.papi_timeloop_tot_ins"]) == v * ITERS * RANKS
            assert float(row["metrics.papi_timeloop_count"]) == ITERS

    def test_metrics_in_cache(self, tmp_path):
        self._run(tmp_path)
        cache = ExecutionCache(tmp_path / "cache.db")
        res = cache.get_cached_result(params={"size": 2}, repetition=1)
        assert res is not None
        assert res["metrics"]["papi_timeloop_tot_cyc"] == 2 * ITERS * RANKS

    @pytest.mark.skipif(not SKOPT_AVAILABLE, reason="scikit-optimize not installed")
    def test_bayesian_objective_on_papi_metric(self, tmp_path):
        rows = self._run(tmp_path, bayesian=True)
        assert rows
        assert all(r["metrics.papi_timeloop_tot_cyc"] != "" for r in rows)

    def test_hl_api_nested_regions_and_threads(self, tmp_path):
        rows = self._run(tmp_path, mode_args="--mode hl")
        assert len(rows) == 2
        for row in rows:
            v = int(row["vars.size"])
            # 2 threads summed, ranks summed; count = max instances over threads
            expected = v * ITERS * 2 * RANKS
            for region in ("timeloop", "solve"):
                assert float(row[f"metrics.papi_{region}_tot_cyc"]) == expected
                assert float(row[f"metrics.papi_{region}_count"]) == ITERS

    # -- C1: create_folders_upfront renders templates before execution_dir is set --

    def test_create_folders_upfront_collects_metrics(self, tmp_path):
        rows = self._run(tmp_path, bench_extra={"create_folders_upfront": True})
        assert len(rows) == 2
        for row in rows:
            v = int(row["vars.size"])
            assert float(row["metrics.papi_timeloop_tot_cyc"]) == v * ITERS * RANKS

    def test_create_folders_upfront_dry_run(self, tmp_path):
        self._run(tmp_path, bench_extra={"create_folders_upfront": True}, dry=True)

    # -- C2: {{ papi.env }} stays defined when the probe is disabled --

    def test_disabled_probe_papi_env_renders_empty(self, tmp_path):
        rows = self._run(
            tmp_path, papi_extra={"enabled": False},
            command="{{ papi.env }} echo ok > {{ execution_dir }}/ok.txt")
        assert len(rows) == 2
        assert not any(k.startswith("metrics.papi_") for k in rows[0])
        run_dir = Path(self.config.benchmark.workdir)
        assert len(list(run_dir.rglob("ok.txt"))) == 2
        assert not list(run_dir.rglob("__iops_runtime_papi.sh"))

    def test_local_preflight_without_papi_stops_before_any_test(self, tmp_path, monkeypatch):
        import os
        path = os.pathsep.join(
            d for d in os.environ["PATH"].split(os.pathsep)
            if d and not (Path(d) / "papi_avail").exists()
        )
        monkeypatch.setenv("PATH", path)
        with pytest.raises(ConfigValidationError, match="papi_avail not found"):
            self._run(
                tmp_path, preflight=True,
                command="{{ papi.env }} echo ok > {{ execution_dir }}/ok.txt")
        assert not list((tmp_path / "workdir").rglob("ok.txt"))

    # -- the first test that ran must carry the expected results --

    def _assert_stopped_after_first(self, rows, caplog, *expected):
        assert self.runner.stop_reason == "missing_results"
        assert self.runner._run_outcome(crashed=False) == "missing_results"
        assert len(rows) == 1
        errors = " ".join(r.getMessage() for r in caplog.records
                          if r.levelno >= logging.ERROR)
        for text in expected:
            assert text in errors

    def test_no_papi_output_stops_after_first_test(self, tmp_path, caplog):
        with caplog.at_level(logging.ERROR):
            rows = self._run(tmp_path, command="echo ok > {{ execution_dir }}/ok.txt")
        self._assert_stopped_after_first(rows, caplog, "no counters collected",
                                         "probes.papi.enabled: false")

    def test_dropped_event_stops_after_first_test(self, tmp_path, caplog):
        with caplog.at_level(logging.ERROR):
            rows = self._run(tmp_path, mode_args="--drop PAPI_TOT_INS")
        self._assert_stopped_after_first(rows, caplog, "['PAPI_TOT_INS'] were not counted")

    def test_missing_region_stops_after_first_test(self, tmp_path, caplog):
        with caplog.at_level(logging.ERROR):
            rows = self._run(tmp_path, papi_extra={"regions": ["TimeLoop", "Nope"]})
        self._assert_stopped_after_first(rows, caplog, "['Nope']")

    def test_missing_bayesian_objective_stops_after_first_test(self, tmp_path, caplog):
        # The name passes load (no regions), but the application never reports it.
        with caplog.at_level(logging.ERROR):
            rows = self._run(tmp_path, bayesian=True, objective="papi_nope_tot_cyc")
        self._assert_stopped_after_first(rows, caplog, "'papi_nope_tot_cyc'",
                                         "papi_timeloop_tot_cyc")

    def test_complete_results_do_not_stop(self, tmp_path):
        rows = self._run(tmp_path, papi_extra={"regions": ["TimeLoop"]})
        assert self.runner.stop_reason is None
        assert len(rows) == 2

    def test_failed_first_test_is_not_checked(self, tmp_path):
        # Only a test that succeeded says anything about the results.
        rows = self._run(tmp_path, command=(
            "{% if size == 1 %}exit 1{% else %}" + sys.executable + " " + str(FAKE_APP)
            + " --ranks 1 --iters 1{% endif %}"))
        assert self.runner.stop_reason is None
        assert len(rows) == 2

    def test_cached_first_test_is_not_checked(self, tmp_path, caplog):
        self._run(tmp_path, results="r1")
        # Cache hits are skipped; the check runs on the first executed test.
        with caplog.at_level(logging.ERROR):
            rows = self._run(tmp_path, use_cache=True, results="r2",
                             bench_extra={"repetitions": 2},
                             mode_args="--drop PAPI_TOT_INS")
        assert self.runner.cache_hits == 2
        assert self.runner.stop_reason == "missing_results"
        assert len(rows) == 3

    def test_parallel_run_stops(self, tmp_path):
        rows = self._run(tmp_path, bench_extra={"parallel": 2},
                         command="echo ok > {{ execution_dir }}/ok.txt")
        assert self.runner.stop_reason == "missing_results"
        assert 1 <= len(rows) <= 2

    def test_stop_cancels_submitted_jobs(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(IOPSRunner, "_cleanup_remaining_jobs",
                            lambda self: calls.append(1))
        self._run(tmp_path, command="echo ok > {{ execution_dir }}/ok.txt")
        # Once when the check stops the run, once more at the end of run().
        assert len(calls) == 2

    def test_cli_run_missing_counters_exits_nonzero(self, tmp_path):
        import os
        import subprocess
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        cfg = {
            "benchmark": {"name": "papi cli", "workdir": str(workdir), "executor": "local",
                          "probes": {"papi": {"events": ["PAPI_TOT_CYC"]}}},
            "vars": {"size": {"type": "int", "sweep": {"mode": "list", "values": [1, 2]}}},
            "command": {"template": "echo ok > {{ execution_dir }}/ok.txt"},
            "scripts": [{"name": "app",
                         "script_template": "#!/bin/bash\n{{ command.template }}\n"}],
            "output": {"sink": {"type": "csv", "path": str(workdir / "results.csv")}},
        }
        config_file = tmp_path / "cli.yaml"
        config_file.write_text(yaml.dump(cfg))
        # papi_avail stub so the local pre-flight passes and the runtime check acts.
        stub = tmp_path / "bin"
        stub.mkdir()
        (stub / "papi_avail").write_text("#!/bin/bash\nexit 0\n")
        (stub / "papi_avail").chmod(0o755)
        env = {**os.environ, "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}",
               "IOPS_NO_RUN_REGISTRY": "1"}
        env.pop("KOKKOS_TOOLS_LIBS", None)
        result = subprocess.run(
            [sys.executable, "-m", "iops.main", "run", str(config_file)],
            capture_output=True, text=True, env=env, cwd=tmp_path, timeout=120,
        )
        out = result.stdout + result.stderr
        assert result.returncode == 1, out
        assert "did not produce the results" in out
        assert len(list(workdir.rglob("ok.txt"))) == 1

    def test_cli_run_without_papi_exits_nonzero(self, tmp_path):
        import os
        import subprocess
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        cfg = {
            "benchmark": {"name": "papi cli", "workdir": str(workdir), "executor": "local",
                          "probes": {"papi": {"events": ["PAPI_TOT_CYC"]}}},
            "vars": {"size": {"type": "int", "sweep": {"mode": "list", "values": [1]}}},
            "command": {"template": "echo ok > {{ execution_dir }}/ok.txt"},
            "scripts": [{"name": "app",
                         "script_template": "#!/bin/bash\n{{ command.template }}\n"}],
            "output": {"sink": {"type": "csv", "path": str(workdir / "results.csv")}},
        }
        config_file = tmp_path / "cli.yaml"
        config_file.write_text(yaml.dump(cfg))
        path = os.pathsep.join(
            d for d in os.environ["PATH"].split(os.pathsep)
            if d and not (Path(d) / "papi_avail").exists()
        )
        env = {**os.environ, "PATH": path, "IOPS_NO_RUN_REGISTRY": "1"}
        result = subprocess.run(
            [sys.executable, "-m", "iops.main", "run", str(config_file)],
            capture_output=True, text=True, env=env, cwd=tmp_path, timeout=120,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        assert "papi_avail not found" in result.stdout + result.stderr
        assert not list(workdir.rglob("ok.txt"))

    # -- I1: cache entries must carry counters for the current events --

    def test_cache_rerun_with_other_events_reexecutes(self, tmp_path):
        self._run(tmp_path, events=["PAPI_TOT_CYC"], results="r1")
        rows = self._run(tmp_path, events=["PAPI_TOT_INS"], use_cache=True, results="r2")
        assert self.runner.cache_hits == 0
        for row in rows:
            v = int(row["vars.size"])
            assert float(row["metrics.papi_timeloop_tot_ins"]) == v * ITERS * RANKS

    def test_cache_rerun_with_same_events_is_hit(self, tmp_path):
        self._run(tmp_path, events=["PAPI_TOT_CYC"], results="r1")
        rows = self._run(tmp_path, events=["PAPI_TOT_CYC"], use_cache=True, results="r2")
        assert self.runner.cache_hits == 2
        assert all(row["metrics.papi_timeloop_tot_cyc"] != "" for row in rows)

    def test_cache_without_papi_then_probe_enabled_reexecutes(self, tmp_path):
        self._run(tmp_path, papi_extra={"enabled": False}, results="r1",
                  command="echo ok > {{ execution_dir }}/ok.txt")
        rows = self._run(tmp_path, events=["PAPI_TOT_CYC"], use_cache=True, results="r2")
        assert self.runner.cache_hits == 0
        assert all(row["metrics.papi_timeloop_tot_cyc"] != "" for row in rows)

    def test_cache_without_probe_unchanged(self, tmp_path):
        cmd = "echo ok > {{ execution_dir }}/ok.txt"
        self._run(tmp_path, events=None, command=cmd, results="r1")
        self._run(tmp_path, events=None, command=cmd, use_cache=True, results="r2")
        assert self.runner.cache_hits == 2


# --------------------------------------------------------------------------- #
# Task 7: collection in the Slurm executors
# --------------------------------------------------------------------------- #

import json as _json
from unittest.mock import patch

from iops.config.models import PapiProbeConfig
from iops.execution.executors import (
    BaseExecutor,
    KICKOFF_STATUS_FILENAME,
    KickoffSingleAllocationExecutor,
    SlurmExecutor,
)


def _slurm_cfg():
    cfg = Mock()
    cfg.execution.status_check_delay = 1
    cfg.benchmark.slurm_options = None
    cfg.benchmark.probes = SimpleNamespace(
        papi=PapiProbeConfig(events=["PAPI_TOT_CYC"], enabled=True)
    )
    return cfg


def _kickoff_cfg():
    cfg = Mock()
    cfg.execution.status_check_delay = 1
    cfg.benchmark.slurm_options.allocation.test_timeout = 300
    cfg.benchmark.probes = SimpleNamespace(
        papi=PapiProbeConfig(events=["PAPI_TOT_CYC"], enabled=True)
    )
    return cfg


def _slurm_test(tmp_path):
    exec_dir = tmp_path / "exec_001"
    exec_dir.mkdir(parents=True, exist_ok=True)
    test = Mock()
    test.execution_id = 1
    test.execution_dir = exec_dir
    test.post_script_file = None
    test.metadata = {"__jobid": "12345"}
    test.papi_events = lambda: ["PAPI_TOT_CYC"]
    metric = Mock()
    metric.name = "bw"
    test.parser = Mock()
    test.parser.metrics = [metric]
    return test


def _run_slurm(executor, test, parse_ok=True):
    with patch.object(executor, "_squeue_state", return_value=None), \
         patch.object(executor, "_scontrol_info",
                      return_value={"state": "COMPLETED", "exitcode": "0:0"}), \
         patch.object(executor, "_try_parse_metrics", return_value=parse_ok):
        executor.wait_and_collect(test)


def _run_kickoff(executor, test, status="SUCCEEDED", parse_ok=True):
    (test.execution_dir / KICKOFF_STATUS_FILENAME).write_text(
        _json.dumps({"status": status})
    )
    executor.status_poll_interval = 0
    with patch.object(executor, "_try_parse_metrics", return_value=parse_ok):
        executor.wait_and_collect(test)


class TestPapiSlurm:
    def test_slurm_collects_rank_files(self, tmp_path):
        ex = SlurmExecutor(_slurm_cfg())
        test = _slurm_test(tmp_path)
        _write_two_ranks(test)
        _run_slurm(ex, test)
        assert test.metadata["metrics"]["papi_timeloop_tot_cyc"] == 60
        assert test.metadata["__papi"]["ranks_reported"] == 2

    def test_kickoff_collects_rank_files(self, tmp_path):
        ex = KickoffSingleAllocationExecutor(_kickoff_cfg(), tmp_path / "k.sh")
        test = _slurm_test(tmp_path)
        _write_two_ranks(test)
        _run_kickoff(ex, test)
        assert test.metadata["metrics"]["papi_timeloop_tot_cyc"] == 60
        assert test.metadata["__papi"]["ranks_reported"] == 2

    def test_slurm_hook_called_once_on_success(self, tmp_path):
        ex = SlurmExecutor(_slurm_cfg())
        test = _slurm_test(tmp_path)
        with patch.object(BaseExecutor, "_store_papi_metrics") as spy:
            _run_slurm(ex, test)
        spy.assert_called_once_with(test)

    def test_kickoff_hook_called_once_on_success(self, tmp_path):
        ex = KickoffSingleAllocationExecutor(_kickoff_cfg(), tmp_path / "k.sh")
        test = _slurm_test(tmp_path)
        with patch.object(BaseExecutor, "_store_papi_metrics") as spy:
            _run_kickoff(ex, test)
        spy.assert_called_once_with(test)

    def test_slurm_parser_failure_skips_papi(self, tmp_path):
        ex = SlurmExecutor(_slurm_cfg())
        test = _slurm_test(tmp_path)
        _write_two_ranks(test)
        with patch.object(BaseExecutor, "_store_papi_metrics") as spy:
            _run_slurm(ex, test, parse_ok=False)
        spy.assert_not_called()
        assert "papi_timeloop_tot_cyc" not in test.metadata["metrics"]

    def test_kickoff_parser_failure_skips_papi(self, tmp_path):
        ex = KickoffSingleAllocationExecutor(_kickoff_cfg(), tmp_path / "k.sh")
        test = _slurm_test(tmp_path)
        _write_two_ranks(test)
        # Kickoff has no early return: the hook runs, but the status was
        # downgraded to FAILED so store_papi_metrics must collect nothing.
        _run_kickoff(ex, test, parse_ok=False)
        assert test.metadata["__executor_status"] == ex.STATUS_FAILED
        assert "papi_timeloop_tot_cyc" not in test.metadata["metrics"]


class TestPapiPreflight:
    @pytest.fixture
    def stubs(self, tmp_path, monkeypatch):
        """Stub papi_avail/papi_native_avail; known names come from env vars."""
        import os
        binroot = tmp_path / "bin"
        binroot.mkdir()
        for tool, var in (("papi_avail", "STUB_PAPI_EVENTS"),
                          ("papi_native_avail", "STUB_PAPI_NATIVE")):
            f = binroot / tool
            f.write_text(
                "#!/bin/bash\n"
                f'for e in ${var}; do [ "$e" = "$2" ] && exit 0; done\nexit 1\n'
            )
            f.chmod(0o755)
        monkeypatch.setenv("PATH", f"{binroot}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STUB_PAPI_EVENTS", "PAPI_TOT_INS PAPI_TOT_CYC")
        monkeypatch.setenv("STUB_PAPI_NATIVE", "")
        monkeypatch.delenv("KOKKOS_TOOLS_LIBS", raising=False)
        import iops.config.loader as pf
        paranoid = tmp_path / "paranoid"
        paranoid.write_text("2\n")
        monkeypatch.setattr(pf, "PERF_EVENT_PARANOID_PATH", paranoid)
        return binroot

    def _cfg(self, sample_config_dict, tmp_path, events=("PAPI_TOT_INS",), env=None,
             executor="local"):
        papi = {"events": list(events)}
        if env:
            papi["env"] = env
        cfg = _load(sample_config_dict, tmp_path, papi=papi)
        cfg.benchmark.executor = executor
        return cfg

    def _run(self, cfg, caplog):
        from iops.config.loader import check_papi_compatibility
        logger = logging.getLogger("papi_preflight_test")
        with caplog.at_level(logging.INFO, logger=logger.name):
            check_papi_compatibility(cfg, logger)
        return [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_all_good_keeps_enabled_no_warning(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path)
        assert self._run(cfg, caplog) == []
        assert cfg.benchmark.probes.papi.enabled

    def test_missing_papi_avail_stops_local(self, stubs, sample_config_dict, tmp_path,
                                            monkeypatch, caplog):
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        cfg = self._cfg(sample_config_dict, tmp_path)
        with pytest.raises(ConfigValidationError) as exc:
            self._run(cfg, caplog)
        msg = str(exc.value)
        assert "papi_avail not found in PATH" in msg
        assert "papi_component_avail" in msg
        assert "probes.papi.enabled: false" in msg
        # The probe is not silently turned off.
        assert cfg.benchmark.probes.papi.enabled

    def test_unknown_event_stops_local(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path,
                        events=["PAPI_TOT_INS", "BAD_ONE", "BAD_TWO"])
        with pytest.raises(ConfigValidationError) as exc:
            self._run(cfg, caplog)
        msg = str(exc.value)
        assert "BAD_ONE" in msg and "BAD_TWO" in msg and "PAPI_TOT_INS" not in msg
        assert "papi_component_avail" in msg

    def test_native_event_is_accepted(self, stubs, sample_config_dict, tmp_path,
                                      monkeypatch, caplog):
        monkeypatch.setenv("STUB_PAPI_NATIVE", "NATIVE_EV")
        cfg = self._cfg(sample_config_dict, tmp_path, events=["NATIVE_EV"])
        assert self._run(cfg, caplog) == []
        assert cfg.benchmark.probes.papi.enabled

    def test_instant_suffix_stripped_for_check(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path, events=["PAPI_TOT_INS=instant"])
        assert self._run(cfg, caplog) == []
        assert cfg.benchmark.probes.papi.enabled

    def test_templated_event_skipped(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path, events=["{{ nodes }}_EV"])
        assert self._run(cfg, caplog) == []
        assert cfg.benchmark.probes.papi.enabled

    def test_missing_connector_stops_local(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path,
                        env={"KOKKOS_TOOLS_LIBS": str(tmp_path / "nope.so")})
        with pytest.raises(ConfigValidationError, match="KOKKOS_TOOLS_LIBS file does not exist"):
            self._run(cfg, caplog)

    def test_local_failures_listed_in_one_error_after_warnings(
            self, stubs, sample_config_dict, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv("KOKKOS_TOOLS_LIBS", "/somewhere/else.so")
        cfg = self._cfg(sample_config_dict, tmp_path, events=["BAD_ONE"],
                        env={"KOKKOS_TOOLS_LIBS": str(tmp_path / "nope.so")})
        with pytest.raises(ConfigValidationError) as exc:
            self._run(cfg, caplog)
        msg = str(exc.value)
        assert "BAD_ONE" in msg and "nope.so" in msg
        # Warnings are still logged before the run stops.
        assert any("already set in the submission environment" in r.message
                   for r in caplog.records)

    def test_existing_connector_ok(self, stubs, sample_config_dict, tmp_path, caplog):
        lib = tmp_path / "libkp.so"
        lib.write_text("")
        cfg = self._cfg(sample_config_dict, tmp_path, env={"KOKKOS_TOOLS_LIBS": str(lib)})
        assert self._run(cfg, caplog) == []
        assert cfg.benchmark.probes.papi.enabled

    def test_kokkos_tools_libs_in_environ_warns(self, stubs, sample_config_dict, tmp_path,
                                                monkeypatch, caplog):
        monkeypatch.setenv("KOKKOS_TOOLS_LIBS", "/somewhere/else.so")
        cfg = self._cfg(sample_config_dict, tmp_path)
        warns = self._run(cfg, caplog)
        assert cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1
        assert "KOKKOS_TOOLS_LIBS" in warns[0].message
        assert "papi_avail" in warns[0].message
        msg = warns[0].message
        assert "already set in the submission environment (/somewhere/else.so)" in msg
        assert "takes precedence" not in msg

    def test_paranoid_3_warns(self, stubs, sample_config_dict, tmp_path, monkeypatch, caplog):
        import iops.config.loader as pf
        pf.PERF_EVENT_PARANOID_PATH.write_text("3\n")
        cfg = self._cfg(sample_config_dict, tmp_path)
        warns = self._run(cfg, caplog)
        assert cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1 and "perf_event_paranoid" in warns[0].message
        assert "papi_component_avail" in warns[0].message

    def test_slurm_preflight_never_disables(self, stubs, sample_config_dict, tmp_path,
                                            monkeypatch, caplog):
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        cfg = self._cfg(sample_config_dict, tmp_path, executor="slurm",
                        env={"KOKKOS_TOOLS_LIBS": str(tmp_path / "nope.so")})
        warns = self._run(cfg, caplog)
        assert cfg.benchmark.probes.papi.enabled
        assert warns and all("papi_avail" in w.message for w in warns)

    def test_slurm_unknown_events_warn_keep_enabled(self, stubs, sample_config_dict, tmp_path,
                                                    caplog):
        cfg = self._cfg(sample_config_dict, tmp_path, events=["BAD_ONE"], executor="slurm")
        warns = self._run(cfg, caplog)
        assert cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1 and "BAD_ONE" in warns[0].message

    def test_slurm_skips_paranoid(self, stubs, sample_config_dict, tmp_path, caplog):
        import iops.config.loader as pf
        pf.PERF_EVENT_PARANOID_PATH.write_text("3\n")
        cfg = self._cfg(sample_config_dict, tmp_path, executor="slurm")
        assert self._run(cfg, caplog) == []

    def test_event_check_timeout_counts_unknown(self, stubs, sample_config_dict, tmp_path,
                                                monkeypatch, caplog):
        import subprocess
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(a[0], 10)
        monkeypatch.setattr(subprocess, "run", boom)
        cfg = self._cfg(sample_config_dict, tmp_path)
        with pytest.raises(ConfigValidationError, match="unknown to papi_avail"):
            self._run(cfg, caplog)

    def test_probe_absent_runs_no_subprocess(self, stubs, sample_config_dict, tmp_path,
                                             monkeypatch, caplog):
        import subprocess
        from unittest import mock
        cfg = _load(sample_config_dict, tmp_path)
        with mock.patch.object(subprocess, "run") as run:
            assert self._run(cfg, caplog) == []
        run.assert_not_called()


# ---------------------------------------------------------------------------
# Task 9: Jinja-templated events
# ---------------------------------------------------------------------------

class TestPapiTemplatedEvents:
    def _insts(self, sample_config_dict, tmp_path, events, values):
        from iops.execution.matrix import build_execution_matrix
        sample_config_dict["vars"]["ev"] = {
            "type": "str", "sweep": {"mode": "list", "values": list(values)},
        }
        cfg = _load(sample_config_dict, tmp_path, papi={"events": events})
        kept, _ = build_execution_matrix(cfg)
        return cfg, kept

    def test_each_test_gets_own_events(self, sample_config_dict, tmp_path):
        from iops.execution.planner import BasePlanner
        cfg, kept = self._insts(sample_config_dict, tmp_path, ["{{ ev }}"],
                                ["PAPI_TOT_INS", "PAPI_TOT_CYC"])
        planner = BasePlanner.build(cfg)
        seen = set()
        for i, inst in enumerate(kept):
            exec_dir = tmp_path / f"exec_{i}"
            exec_dir.mkdir()
            inst.execution_dir = exec_dir
            planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir, inst)
            env = _source_env(exec_dir / "__iops_runtime_papi.sh")
            assert env["PAPI_EVENTS"] == inst.vars["ev"]
            inst.command_template = "{{ papi.env }} ./app"
            assert f"PAPI_EVENTS={inst.vars['ev']}" in inst.command
            seen.add(env["PAPI_EVENTS"])
        assert seen == {"PAPI_TOT_INS", "PAPI_TOT_CYC"}

    def test_rendered_event_with_comma_raises(self, sample_config_dict, tmp_path):
        from iops.execution.planner import BasePlanner
        cfg, kept = self._insts(sample_config_dict, tmp_path, ["{{ ev }}"],
                                ["PAPI_TOT_INS,PAPI_TOT_CYC"])
        inst = kept[0]
        exec_dir = tmp_path / "exec_0"
        exec_dir.mkdir()
        inst.execution_dir = exec_dir
        planner = BasePlanner.build(cfg)
        with pytest.raises(ConfigValidationError, match="PAPI_TOT_INS,PAPI_TOT_CYC"):
            planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir, inst)

    @pytest.mark.parametrize("value", ["", "   "])
    def test_rendered_empty_event_raises(self, sample_config_dict, tmp_path, value):
        from iops.execution.planner import BasePlanner
        cfg, kept = self._insts(sample_config_dict, tmp_path, ["PAPI_TOT_INS", "{{ ev }}"],
                                [value])
        inst = kept[0]
        exec_dir = tmp_path / "exec_0"
        exec_dir.mkdir()
        inst.execution_dir = exec_dir
        planner = BasePlanner.build(cfg)
        with pytest.raises(ConfigValidationError, match=r"\{\{ ev \}\}.*empty"):
            planner._inject_iops_scripts(SHEBANG_SCRIPT, exec_dir, inst)

    def test_preflight_makes_no_subprocess_call_for_templated(
            self, sample_config_dict, tmp_path, monkeypatch):
        cfg = _load(sample_config_dict, tmp_path, papi={"events": ["{{ ev }}"]})
        cfg.benchmark.executor = "slurm"
        import iops.config.loader as pf
        calls = []
        monkeypatch.setattr(pf.subprocess, "run", lambda *a, **k: calls.append(a))
        pf.check_papi_compatibility(cfg, logging.getLogger("papi_t9"))
        assert calls == []


# --------------------------------------------------------------------------- #
# Task 10: raw per-rank CSV
# --------------------------------------------------------------------------- #


class TestPapiCountsCsv:
    def _rows(self, test):
        import csv as _csv
        from iops.papi.reader import COUNTS_CSV
        with open(test.execution_dir / COUNTS_CSV, newline="") as f:
            return list(_csv.reader(f))

    def test_rows_per_rank_region_event(self, tmp_path):
        test = _coll_test(tmp_path)
        d = test.execution_dir / PAPI_DIRNAME
        write_rank(d, 0, {0: [("timeloop", {"PAPI_TOT_CYC": 10, "PAPI_TOT_INS": 5})]})
        write_rank(d, 1, {0: [("timeloop", {"PAPI_TOT_CYC": 20, "PAPI_TOT_INS": 7})]})
        store_papi_metrics(test, _probes(), logging.getLogger("t"))
        rows = self._rows(test)
        assert rows[0] == ["rank", "region", "event", "value"]
        body = sorted(rows[1:])
        assert len(body) == 6
        assert body == sorted([
            ["0", "timeloop", "PAPI_TOT_CYC", "10"],
            ["0", "timeloop", "PAPI_TOT_INS", "5"],
            ["0", "timeloop", "count", "1"],
            ["1", "timeloop", "PAPI_TOT_CYC", "20"],
            ["1", "timeloop", "PAPI_TOT_INS", "7"],
            ["1", "timeloop", "count", "1"],
        ])

    def test_filtered_region_still_in_csv(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        test = _coll_test(tmp_path)
        d = test.execution_dir / PAPI_DIRNAME
        write_rank(d, 0, {0: [("timeloop", {"PAPI_TOT_CYC": 1}), ("io", {"PAPI_TOT_CYC": 2})]})
        probes = SimpleNamespace(
            papi=PapiProbeConfig(events=["PAPI_TOT_CYC"], regions=["timeloop"])
        )
        store_papi_metrics(test, probes, logging.getLogger("t"))
        assert "papi_io_tot_cyc" not in test.metadata["metrics"]
        assert {r[1] for r in self._rows(test)[1:]} == {"timeloop", "io"}

    def test_no_output_no_csv(self, tmp_path):
        from iops.papi.reader import COUNTS_CSV
        test = _coll_test(tmp_path)
        store_papi_metrics(test, _probes(), logging.getLogger("t"))
        assert not (test.execution_dir / COUNTS_CSV).exists()

    def test_csv_failure_warns_once_and_keeps_metrics(self, tmp_path, caplog, monkeypatch):
        test = _coll_test(tmp_path)
        _write_two_ranks(test)
        import iops.papi.collect as c
        monkeypatch.setattr(c, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")), raising=False)
        with caplog.at_level(logging.WARNING, logger="t"):
            store_papi_metrics(test, _probes(), logging.getLogger("t"))
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
        assert test.metadata["metrics"]["papi_timeloop_tot_cyc"] == 60
        assert test.metadata["__papi"]["ranks_reported"] == 2


# --------------------------------------------------------------------------- #
# Task 11: run metadata registration and "Hardware Counters" report section
# --------------------------------------------------------------------------- #

from iops.reporting.report_generator import ReportGenerator


class TestPapiReport:
    def _run(self, tmp_path, parallel=1, papi=True, reporting=None,
             use_cache=False, name="run", parser=True, metric="val"):
        base = tmp_path / name
        base.mkdir()
        workdir = base / "workdir"
        workdir.mkdir()
        bench = {
            "name": "papi report",
            "workdir": str(workdir),
            "executor": "local",
            "repetitions": 1,
            "random_seed": 42,
            "parallel": parallel,
            "cache_file": str(tmp_path / "cache.db"),
        }
        if papi:
            bench["probes"] = {"papi": {"events": ["PAPI_TOT_CYC"]}}
        cfg = {
            "benchmark": bench,
            "vars": {"size": {"type": "int",
                              "sweep": {"mode": "list", "values": [1, 2, 3]}}},
            "command": {"template": (
                f"{sys.executable} {FAKE_APP} --ranks {RANKS} --iters {ITERS} "
                f"--value {{{{ size }}}}; echo 1 > {{{{ execution_dir }}}}/out.txt")},
            "scripts": [{
                "name": "app",
                "script_template": "#!/bin/bash\n{{ command.template }}\n",
                **({"parser": {
                    "file": "{{ execution_dir }}/out.txt",
                    "metrics": [{"name": metric}],
                    "parser_script": (
                        "def parse(file_path):\n"
                        f"    return {{'{metric}': 1.0}}\n"),
                }} if parser else {}),
            }],
            "output": {"sink": {"type": "csv", "path": str(workdir / "results.csv")}},
        }
        if reporting:
            cfg["reporting"] = reporting
        config_file = tmp_path / f"{name}.yaml"
        config_file.write_text(yaml.dump(cfg))
        config = load_config(config_file)
        args = Mock()
        args.use_cache = use_cache
        args.config_file = None
        args.cache_only = False
        args.fail_fast = False
        args.log_level = "INFO"
        args.max_core_hours = None
        IOPSRunner(config, args).run()
        return Path(config.benchmark.workdir)

    def _metrics(self, run_dir):
        with open(run_dir / "__iops_run_metadata.json") as f:
            return _json.load(f)["metrics"]

    def _report(self, run_dir):
        gen = ReportGenerator(workdir=run_dir)
        gen.load_metadata()
        gen.load_results()
        path = gen.generate_report()
        return gen, path.read_text()

    @pytest.mark.parametrize("parallel", [1, 2])
    def test_metrics_registered_once(self, tmp_path, parallel):
        run_dir = self._run(tmp_path, parallel=parallel)
        names = [m["name"] for m in self._metrics(run_dir)]
        entry = {"name": "papi_timeloop_tot_cyc", "script": "__iops_papi"}
        assert self._metrics(run_dir).count(entry) == 1
        assert len(names) == len(set(names))

    def test_metrics_registered_for_cached_tests(self, tmp_path):
        self._run(tmp_path, name="first")
        run_dir = self._run(tmp_path, name="second", use_cache=True)
        entry = {"name": "papi_timeloop_tot_cyc", "script": "__iops_papi"}
        assert self._metrics(run_dir).count(entry) == 1

    def test_hardware_counters_section(self, tmp_path):
        run_dir = self._run(tmp_path)
        gen, html = self._report(run_dir)
        assert "<h2>Hardware Counters</h2>" in html
        assert "papi_timeloop_tot_cyc" in html
        assert "papi_ranks_reported" in html
        assert not any(m.startswith("papi_") for m in gen._get_metrics())

    def test_section_disabled(self, tmp_path):
        run_dir = self._run(
            tmp_path, reporting={"sections": {"hardware_counters": False}})
        _, html = self._report(run_dir)
        assert "Hardware Counters" not in html

    def test_run_without_papi_has_no_section(self, tmp_path):
        run_dir = self._run(tmp_path, papi=False)
        gen, html = self._report(run_dir)
        assert "Hardware Counters" not in html
        assert gen._get_metrics() == ["val"]
        assert not any(m["script"] == "__iops_papi" for m in self._metrics(run_dir))

    def test_custom_plot_on_papi_metric(self, tmp_path):
        run_dir = self._run(tmp_path, reporting={
          "sections": {"hardware_counters": False},
          "metrics": {
            "papi_timeloop_tot_cyc": {"plots": [
                {"type": "line", "x_var": "size"}]},
        }})
        _, html = self._report(run_dir)
        assert "<h3>papi_timeloop_tot_cyc</h3>" in html
        assert "papi_timeloop_tot_cyc vs size" in html
        assert "Hardware Counters" not in html

    def test_report_for_parser_less_papi_run(self, tmp_path):
        run_dir = self._run(tmp_path, parser=False)
        gen, html = self._report(run_dir)
        assert "<h2>Hardware Counters</h2>" in html
        assert "papi_timeloop_tot_cyc" in html
        # Fallback: objective (none here) + per-region real time (the fake app
        # writes none) + papi_ranks_reported; every counter stays in the section.
        assert gen._get_metrics() == ["papi_ranks_reported"]

    def _gen(self, tmp_path, papi_names, objective=None, parser=()):
        gen = ReportGenerator(workdir=tmp_path)
        gen.metadata = {
            "benchmark": {"bayesian_config": (
                {"objective_metric": objective} if objective else None)},
            "metrics": [{"name": n, "script": "app"} for n in parser]
                       + [{"name": n, "script": "__iops_papi"} for n in papi_names],
        }
        return gen

    def test_parser_less_fallback_selection(self, tmp_path):
        names = ["papi_a_tot_cyc", "papi_a_real_time_nsec", "papi_b_tot_ins",
                 "papi_ranks_reported", "papi_b_real_time_nsec", "papi_a_count"]
        assert self._gen(tmp_path, names)._get_metrics() == [
            "papi_a_real_time_nsec", "papi_ranks_reported", "papi_b_real_time_nsec"]
        assert self._gen(tmp_path, names, objective="papi_b_tot_ins")._get_metrics() == [
            "papi_b_tot_ins", "papi_a_real_time_nsec", "papi_ranks_reported",
            "papi_b_real_time_nsec"]
        # objective that is also a real-time metric is listed once
        assert self._gen(tmp_path, names,
                         objective="papi_b_real_time_nsec")._get_metrics() == [
            "papi_b_real_time_nsec", "papi_a_real_time_nsec", "papi_ranks_reported"]
        # objective not registered as a papi metric is ignored
        assert self._gen(tmp_path, names, objective="bw")._get_metrics() == [
            "papi_a_real_time_nsec", "papi_ranks_reported", "papi_b_real_time_nsec"]

    def test_parser_less_fallback_empty_selection_uses_all(self, tmp_path):
        names = ["papi_a_tot_cyc", "papi_a_count"]
        assert self._gen(tmp_path, names)._get_metrics() == names

    def test_parser_metrics_win_over_fallback(self, tmp_path):
        gen = self._gen(tmp_path, ["papi_ranks_reported"], parser=["bw"])
        assert gen._get_metrics() == ["bw"]

    def test_parser_metric_named_papi_without_probe(self, tmp_path):
        run_dir = self._run(tmp_path, papi=False, metric="papi_x")
        assert not any(m["script"] == "__iops_papi" for m in self._metrics(run_dir))
        gen, html = self._report(run_dir)
        assert "Hardware Counters" not in html
        assert gen._get_metrics() == ["papi_x"]


# ============================================================================ #
# Import order
# ============================================================================ #

class TestPapiImports:
    """Each iops.papi module can be imported first, in a fresh interpreter."""

    @pytest.mark.parametrize(
        "module", ["env", "naming", "reader", "collect"]
    )
    def test_module_imports_first(self, module):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-c", f"import iops.papi.{module}"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr


# ============================================================================ #
# Short event names: config
# ============================================================================ #

NVML_ENERGY = "nvml:::NVIDIA_A100-PCIE-40GB:device_0:total_energy_consumption"


class TestPapiShortNamesConfig:
    def test_mapping_form_parses(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path,
                    {"events": {"gpu_energy": NVML_ENERGY, "ins": "PAPI_TOT_INS"}})
        papi = cfg.benchmark.probes.papi
        assert papi.events == [NVML_ENERGY, "PAPI_TOT_INS"]
        assert papi.event_names == ["gpu_energy", "ins"]

    def test_list_form_has_no_names(self, sample_config_dict, tmp_path):
        cfg = _load(sample_config_dict, tmp_path, {"events": ["PAPI_TOT_INS"]})
        assert cfg.benchmark.probes.papi.event_names == [None]

    def test_short_name_invalid_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="GPU-energy"):
            _load(sample_config_dict, tmp_path, {"events": {"GPU-energy": NVML_ENERGY}})

    def test_short_name_count_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="instance count"):
            _load(sample_config_dict, tmp_path, {"events": {"count": "PAPI_TOT_INS"}})

    def test_short_name_non_string_key_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="invalid name"):
            _load(sample_config_dict, tmp_path, {"events": {1: "PAPI_TOT_INS"}})

    def test_mapping_duplicate_event_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="PAPI_TOT_INS"):
            _load(sample_config_dict, tmp_path,
                  {"events": {"a": "PAPI_TOT_INS", "b": "PAPI_TOT_INS"}})

    def test_mapping_empty_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="events"):
            _load(sample_config_dict, tmp_path, {"events": {}})

    def test_mapping_blank_event_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="events.a"):
            _load(sample_config_dict, tmp_path, {"events": {"a": "  "}})

    def test_mapping_event_with_comma_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="comma"):
            _load(sample_config_dict, tmp_path, {"events": {"a": "PAPI_TOT_INS,PAPI_TOT_CYC"}})


# ============================================================================ #
# Short event names: metric names
# ============================================================================ #

class TestPapiShortNames:
    def _names_test(self, tmp_path, events):
        test = _coll_test(tmp_path)
        test.papi_events = lambda: list(events)
        return test

    def test_metric_name_with_short(self):
        assert metric_name("TimeLoop", NVML_ENERGY, "gpu_energy") == "papi_timeloop_gpu_energy"
        assert metric_name("TimeLoop", "PAPI_TOT_CYC") == "papi_timeloop_tot_cyc"

    def test_reader_applies_short_names(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {NVML_ENERGY: "10", "PAPI_TOT_INS": "5"})]})
        c = collect_papi(tmp_path, None, "sum", _LOG,
                         event_names={NVML_ENERGY: "gpu_energy", "PAPI_TOT_INS": "ins"})
        assert c.metrics["papi_timeloop_gpu_energy"] == 10
        assert c.metrics["papi_timeloop_ins"] == 5
        assert c.metrics["papi_timeloop_count"] == 1
        assert not any("nvml" in k or "tot_ins" in k for k in c.metrics)

    def test_reader_keeps_papi_own_keys(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"PAPI_TOT_INS": "5", "cycles": "7"})]})
        c = collect_papi(tmp_path, None, "sum", _LOG, event_names={"PAPI_TOT_INS": "ins"})
        assert c.metrics["papi_timeloop_cycles"] == 7

    @pytest.mark.parametrize("configured,in_file", [
        ("x:power=instant", "x:power"),
        ("x:power", "x:power=instant"),
    ])
    def test_short_name_matches_ignoring_qualifier(self, tmp_path, configured, in_file):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {in_file: "40"})]})
        c = collect_papi(tmp_path, None, "sum", _LOG, event_names={configured: "gpu_power"})
        assert "papi_timeloop_gpu_power" in c.metrics

    def test_short_name_collision_first_wins(self, tmp_path, caplog):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"cycles": "7", "PAPI_TOT_INS": "5"})]})
        with caplog.at_level(logging.WARNING):
            c = collect_papi(tmp_path, None, "sum", _LOG, event_names={"PAPI_TOT_INS": "cycles"})
        assert c.metrics["papi_timeloop_cycles"] in (5, 7)
        assert len([r for r in caplog.records if "already in use" in r.getMessage()]) == 1

    def test_config_without_event_names_uses_derived_names(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        test = self._names_test(tmp_path, ["PAPI_TOT_INS"])
        write_rank(test.execution_dir / PAPI_DIRNAME, 0, {0: [("TimeLoop", {"PAPI_TOT_INS": "5"})]})
        store_papi_metrics(test, SimpleNamespace(papi=PapiProbeConfig(events=["PAPI_TOT_INS"])),
                           logging.getLogger("t"))
        assert test.metadata["metrics"]["papi_timeloop_tot_ins"] == 5

    def test_store_pairs_names_with_rendered_events(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        test = self._names_test(tmp_path, ["PAPI_TOT_INS"])
        write_rank(test.execution_dir / PAPI_DIRNAME, 0, {0: [("TimeLoop", {"PAPI_TOT_INS": "5"})]})
        cfg = PapiProbeConfig(events=["{{ ev }}"], event_names=["e"])
        store_papi_metrics(test, SimpleNamespace(papi=cfg), logging.getLogger("t"))
        assert test.metadata["metrics"]["papi_timeloop_e"] == 5

    def test_counts_csv_keeps_full_names(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        from iops.papi.reader import COUNTS_CSV
        test = self._names_test(tmp_path, [NVML_ENERGY])
        write_rank(test.execution_dir / PAPI_DIRNAME, 0, {0: [("TimeLoop", {NVML_ENERGY: "10"})]})
        cfg = PapiProbeConfig(events=[NVML_ENERGY], event_names=["gpu_energy"])
        store_papi_metrics(test, SimpleNamespace(papi=cfg), logging.getLogger("t"))
        rows = list(csv.reader(open(test.execution_dir / COUNTS_CSV)))
        assert ["0", "TimeLoop", NVML_ENERGY, "10"] in rows

    def test_e2e_mapping_form(self, tmp_path):
        rows = TestPapiEndToEnd()._run(tmp_path, papi_extra={"events": {"ins": "PAPI_TOT_INS"}})
        assert len(rows) == 2
        for row in rows:
            assert float(row["metrics.papi_timeloop_ins"]) == int(row["vars.size"]) * ITERS * RANKS
            assert "metrics.papi_timeloop_tot_ins" not in row


# ============================================================================ #
# Instantaneous events
# ============================================================================ #

POWER = "x:power"


def _three_instances(papi_dir, rank=0, values=("40", "50", "60"), defs=None):
    write_rank(papi_dir, rank, {0: [("TimeLoop", {POWER: v}) for v in values]},
               event_definitions=defs)


class TestPapiInstantEvents:
    def test_instant_event_averaged_by_type(self, tmp_path):
        _three_instances(tmp_path, defs={POWER: {"component": "x", "type": "instant"}})
        c = collect_papi(tmp_path, None, "sum", _LOG)
        assert c.metrics["papi_timeloop_x_power"] == 50

    def test_instant_event_averaged_by_suffix(self, tmp_path):
        _three_instances(tmp_path)
        c = collect_papi(tmp_path, None, "sum", _LOG, instant_events={POWER})
        assert c.metrics["papi_timeloop_x_power"] == 50

    def test_delta_event_still_summed(self, tmp_path):
        _three_instances(tmp_path, defs={POWER: {"component": "x", "type": "delta"}})
        c = collect_papi(tmp_path, None, "sum", _LOG, instant_events={POWER})
        assert c.metrics["papi_timeloop_x_power"] == 150

    def test_instant_event_averaged_across_threads(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("TimeLoop", {POWER: "40"}), ("TimeLoop", {POWER: "60"})],
                                 1: [("TimeLoop", {POWER: "80"})]})
        c = collect_papi(tmp_path, None, "sum", _LOG, instant_events={POWER})
        assert c.metrics["papi_timeloop_x_power"] == 60

    def test_instant_ranks_use_aggregate(self, tmp_path):
        _three_instances(tmp_path, rank=0, values=("40", "50", "60"))
        _three_instances(tmp_path, rank=1, values=("60", "70", "80"))
        c = collect_papi(tmp_path, None, "max", _LOG, instant_events={POWER})
        assert c.metrics["papi_timeloop_x_power"] == 70

    def test_counts_csv_instant_is_per_rank_mean(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        from iops.papi.reader import COUNTS_CSV
        test = _coll_test(tmp_path)
        test.papi_events = lambda: [f"{POWER}=instant"]
        _three_instances(test.execution_dir / PAPI_DIRNAME)
        cfg = PapiProbeConfig(events=[f"{POWER}=instant"], event_names=["gpu_power"])
        store_papi_metrics(test, SimpleNamespace(papi=cfg), logging.getLogger("t"))
        assert test.metadata["metrics"]["papi_timeloop_gpu_power"] == 50
        rows = list(csv.reader(open(test.execution_dir / COUNTS_CSV)))
        row = next(r for r in rows if r[2] == POWER)
        assert float(row[3]) == 50


# ============================================================================ #
# Final-review fixes: "=" qualifiers and the cache guard
# ============================================================================ #

class TestPapiShortNamesReviewFixes:
    def test_event_key_strips_only_instant(self):
        from iops.papi.reader import event_key
        assert event_key("x:power=instant") == "x:power"
        assert event_key("perf::A:c=1") == "perf::A:c=1"

    def test_short_names_distinguish_equals_qualifiers(self, tmp_path):
        write_rank(tmp_path, 0, {0: [("R", {"perf::A:c=1": "100", "perf::A:c=2": "7"})]})
        c = collect_papi(tmp_path, None, "sum", _LOG,
                         event_names={"perf::A:c=1": "c1", "perf::A:c=2": "c2"})
        assert c.metrics["papi_r_c1"] == 100
        assert c.metrics["papi_r_c2"] == 7

    def test_mapping_same_event_with_and_without_instant_rejected(self, sample_config_dict, tmp_path):
        with pytest.raises(ConfigValidationError, match="more than once"):
            _load(sample_config_dict, tmp_path,
                  {"events": {"a": "x:power", "b": "x:power=instant"}})

    def _cache_test(self, names):
        from iops.config.models import PapiProbeConfig
        return SimpleNamespace(papi_events=lambda: [NVML_ENERGY],
                               papi_config=PapiProbeConfig(events=[NVML_ENERGY], event_names=names))

    def test_cache_rejects_renamed_short_name(self):
        from iops.papi.collect import cache_entry_matches
        m = {"papi_ranks_reported": 1}
        md = {"__papi": {"events": [NVML_ENERGY], "event_names": ["gpu_energy"]}}
        assert cache_entry_matches(self._cache_test(["gpu_energy"]), m, md) is True
        assert cache_entry_matches(self._cache_test(["energy"]), m, md) is False
        assert cache_entry_matches(self._cache_test([None]), m, md) is False

    def test_cache_entry_without_names_counts_as_list_form(self):
        from iops.papi.collect import cache_entry_matches
        m = {"papi_ranks_reported": 1}
        md = {"__papi": {"events": [NVML_ENERGY]}}
        assert cache_entry_matches(self._cache_test([None]), m, md) is True
        assert cache_entry_matches(self._cache_test(["gpu_energy"]), m, md) is False

    def test_store_records_short_names(self, tmp_path):
        from iops.config.models import PapiProbeConfig
        test = _coll_test(tmp_path)
        test.papi_events = lambda: [NVML_ENERGY]
        write_rank(test.execution_dir / PAPI_DIRNAME, 0, {0: [("TimeLoop", {NVML_ENERGY: "10"})]})
        cfg = PapiProbeConfig(events=[NVML_ENERGY], event_names=["gpu_energy"])
        store_papi_metrics(test, SimpleNamespace(papi=cfg), logging.getLogger("t"))
        assert test.metadata["__papi"]["event_names"] == ["gpu_energy"]


# ---------------------------------------------------------------------------
# Kokkos Tools official PAPI connector: region names carry a type prefix
# ---------------------------------------------------------------------------

from iops.papi.naming import KOKKOS_REGION_PREFIX, kokkos_region_name

KR = KOKKOS_REGION_PREFIX  # "kokkosp_profile_region:"


def _official_rank(papi_dir, rank=0):
    """A rank file shaped like the official connector's (Dyablo, M0 k5_official)."""
    return write_rank(papi_dir, rank, {0: [
        (KR + "Total", {"PAPI_TOT_CYC": "100"}),
        (KR + "TimeLoop", {"PAPI_TOT_CYC": "30"}),
        (KR + "TimeLoop", {"PAPI_TOT_CYC": "40"}),
        (KR + "AMR: adapt", {"PAPI_TOT_CYC": "5"}),
        ("kokkosp_parallel_for:HyperbolicUpdate::flux", {"PAPI_TOT_CYC": "7"}),
        ("kokkosp_parallel_scan:AMRmesh::init", {"PAPI_TOT_CYC": "2"}),
        ("kokkosp_deep_copy", {"PAPI_TOT_CYC": "1"}),
        ("kokkosp_deep_copy", {"PAPI_TOT_CYC": "1"}),
    ]})


class TestPapiOfficialConnectorNames:
    @pytest.mark.parametrize("raw,expected", [
        (KR + "TimeLoop", "TimeLoop"),
        (KR + "AMR: adapt", "AMR: adapt"),          # a colon in the name stays
        (KR + KR + "x", KR + "x"),                  # only one prefix is removed
        (KR, KR),                                   # nothing left: keep as written
        ("TimeLoop", "TimeLoop"),
        ("kokkosp_parallel_for:Foo", "kokkosp_parallel_for:Foo"),
        ("kokkosp_deep_copy", "kokkosp_deep_copy"),
        ("IO:3", "IO:3"),                           # profile section, kept
    ])
    def test_kokkos_region_name(self, raw, expected):
        assert kokkos_region_name(raw) == expected

    def test_configured_regions_match_official_names(self, tmp_path, caplog):
        _official_rank(tmp_path)
        with caplog.at_level(logging.WARNING, logger=_LOG.name):
            res = collect_papi(tmp_path, ["Total", "TimeLoop"], "sum", _LOG)
        assert res.metrics["papi_total_tot_cyc"] == 100
        assert res.metrics["papi_timeloop_tot_cyc"] == 70
        assert res.metrics["papi_timeloop_count"] == 2
        assert not any("kokkosp" in k for k in res.metrics)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_metric_names_same_for_both_connectors(self, tmp_path):
        official, custom = tmp_path / "official", tmp_path / "custom"
        write_rank(official, 0, {0: [(KR + "TimeLoop", {"PAPI_TOT_CYC": "3"})]})
        write_rank(custom, 0, {0: [("TimeLoop", {"PAPI_TOT_CYC": "3"})]})
        a = collect_papi(official, ["TimeLoop"], "sum", _LOG).metrics
        b = collect_papi(custom, ["TimeLoop"], "sum", _LOG).metrics
        assert a == b

    def test_kernels_and_copies_keep_their_names(self, tmp_path):
        _official_rank(tmp_path)
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_kokkosp_parallel_for_hyperbolicupdate__flux_tot_cyc"] == 7
        assert res.metrics["papi_kokkosp_parallel_scan_amrmesh__init_tot_cyc"] == 2
        assert res.metrics["papi_kokkosp_deep_copy_count"] == 2
        assert res.metrics["papi_amr__adapt_tot_cyc"] == 5

    def test_kernel_selected_by_its_full_name(self, tmp_path):
        _official_rank(tmp_path)
        res = collect_papi(tmp_path, ["kokkosp_parallel_for:HyperbolicUpdate::flux"],
                           "sum", _LOG)
        assert res.metrics["papi_kokkosp_parallel_for_hyperbolicupdate__flux_tot_cyc"] == 7
        assert not any(k.startswith("papi_timeloop_") for k in res.metrics)

    def test_rank_file_regions_use_stripped_names(self, tmp_path):
        rd = read_rank_file(_official_rank(tmp_path))
        assert rd.totals["TimeLoop"]["PAPI_TOT_CYC"] == 70
        assert rd.counts["TimeLoop"] == 2
        assert KR + "TimeLoop" not in rd.totals
        assert "kokkosp_deep_copy" in rd.totals

    def test_bare_and_prefixed_in_one_file_are_not_merged(self, tmp_path):
        # A code with its own PAPI markers *and* the connector: two different
        # measurements of "TimeLoop"; merging them would double count.
        write_rank(tmp_path, 0, {0: [("TimeLoop", {"PAPI_TOT_CYC": "1"}),
                                     (KR + "TimeLoop", {"PAPI_TOT_CYC": "2"})]})
        res = collect_papi(tmp_path, None, "sum", _LOG)
        assert res.metrics["papi_timeloop_tot_cyc"] == 1
        assert res.metrics["papi_kokkosp_profile_region_timeloop_tot_cyc"] == 2

    def test_counts_csv_uses_stripped_region_names(self, tmp_path):
        test = _coll_test(tmp_path)
        _official_rank(test.execution_dir / PAPI_DIRNAME)
        store_papi_metrics(test, _probes(), logging.getLogger("t"))
        csv_path = next(test.execution_dir.rglob("*.csv"))
        regions = {row["region"] for row in csv.DictReader(open(csv_path))}
        assert "TimeLoop" in regions and KR + "TimeLoop" not in regions
