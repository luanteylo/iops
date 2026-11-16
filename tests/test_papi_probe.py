"""Tests for the PAPI hardware-counter probe (no PAPI install needed)."""

import logging

import pytest
import yaml

from conftest import load_config
from iops.config.models import ConfigValidationError
from iops.papi.config import papi_active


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


def write_rank(papi_dir, rank, threads, subdir=HL_SUBDIR):
    """threads: {tid: [(region_name, {event: value}), ...]}"""
    out = Path(papi_dir) / subdir
    out.mkdir(parents=True, exist_ok=True)
    data = {"papi_version": "7.0.0", "threads": {}}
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
    def _run(self, tmp_path, mode_args="", bayesian=False, env=None):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        cfg = {
            "benchmark": {
                "name": "papi e2e",
                "workdir": str(workdir),
                "executor": "local",
                "repetitions": 1,
                "random_seed": 42,
                "cache_file": str(tmp_path / "cache.db"),
                "probes": {"papi": {
                    "events": ["PAPI_TOT_CYC", "PAPI_TOT_INS"],
                    "env": env or {},
                }},
            },
            "vars": {"size": {"type": "int",
                              "sweep": {"mode": "list", "values": [1, 2]}}},
            "command": {"template": (
                f"{sys.executable} {FAKE_APP} --ranks {RANKS} --iters {ITERS} "
                f"--value {{{{ size }}}} {mode_args}")},
            "scripts": [{
                "name": "app",
                "script_template": "#!/bin/bash\n{{ command.template }}\n",
            }],
            "output": {"sink": {"type": "csv", "path": str(workdir / "results.csv")}},
        }
        if bayesian:
            cfg["benchmark"]["search_method"] = "bayesian"
            cfg["benchmark"]["bayesian_config"] = {
                "objective_metric": "papi_timeloop_tot_cyc",
                "objective": "maximize",
                "n_iterations": 3,
                "n_initial_points": 2,
            }
        config_file = tmp_path / "e2e.yaml"
        config_file.write_text(yaml.dump(cfg))
        config = load_config(config_file)
        base = Path(config.benchmark.workdir).parent
        args = Mock()
        args.use_cache = False
        args.cache_only = False
        args.log_level = "INFO"
        args.max_core_hours = None
        IOPSRunner(config, args).run()
        with open(base / "results.csv") as f:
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
        import iops.papi.preflight as pf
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
        from iops.papi.preflight import check_papi_compatibility
        logger = logging.getLogger("papi_preflight_test")
        with caplog.at_level(logging.INFO, logger=logger.name):
            check_papi_compatibility(cfg, logger)
        return [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_all_good_keeps_enabled_no_warning(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path)
        assert self._run(cfg, caplog) == []
        assert cfg.benchmark.probes.papi.enabled

    def test_missing_papi_avail_disables_local(self, stubs, sample_config_dict, tmp_path,
                                               monkeypatch, caplog):
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        cfg = self._cfg(sample_config_dict, tmp_path)
        warns = self._run(cfg, caplog)
        assert not cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1
        assert "papi_avail" in warns[0].message and "papi_component_avail" in warns[0].message

    def test_unknown_event_disables_local_single_warning(self, stubs, sample_config_dict,
                                                         tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path,
                        events=["PAPI_TOT_INS", "BAD_ONE", "BAD_TWO"])
        warns = self._run(cfg, caplog)
        assert not cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1
        assert "BAD_ONE" in warns[0].message and "BAD_TWO" in warns[0].message
        assert "papi_component_avail" in warns[0].message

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

    def test_missing_connector_disables_local(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path,
                        env={"KOKKOS_TOOLS_LIBS": str(tmp_path / "nope.so")})
        warns = self._run(cfg, caplog)
        assert not cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1 and "KOKKOS_TOOLS_LIBS" in warns[0].message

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

    def test_paranoid_3_warns(self, stubs, sample_config_dict, tmp_path, monkeypatch, caplog):
        import iops.papi.preflight as pf
        pf.PERF_EVENT_PARANOID_PATH.write_text("3\n")
        cfg = self._cfg(sample_config_dict, tmp_path)
        warns = self._run(cfg, caplog)
        assert cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1 and "perf_event_paranoid" in warns[0].message
        assert "papi_component_avail" in warns[0].message

    def test_non_bash_disables(self, stubs, sample_config_dict, tmp_path, caplog):
        cfg = self._cfg(sample_config_dict, tmp_path)
        cfg.scripts[0].script_template = "#!/bin/sh\necho hi\n"
        warns = self._run(cfg, caplog)
        assert not cfg.benchmark.probes.papi.enabled
        assert len(warns) == 1
        assert "papi_avail" in warns[0].message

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
        import iops.papi.preflight as pf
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
        self._run(cfg, caplog)
        assert not cfg.benchmark.probes.papi.enabled

    def test_probe_absent_runs_no_subprocess(self, stubs, sample_config_dict, tmp_path,
                                             monkeypatch, caplog):
        import subprocess
        from unittest import mock
        cfg = _load(sample_config_dict, tmp_path)
        with mock.patch.object(subprocess, "run") as run:
            assert self._run(cfg, caplog) == []
        run.assert_not_called()
