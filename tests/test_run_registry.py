"""Tests for the per-user run registry (iops/execution/run_registry.py) and `iops where`.

Covers:
1. State directory resolution and the IOPS_NO_RUN_REGISTRY switch
2. Record lifecycle: start, per-test progress, heartbeat, finish
3. Liveness resolution: local PID checks, remote heartbeat age, PID reuse
4. Pruning and robustness (unwritable dir, corrupt and temp files)
5. Runner integration and the `iops where` CLI
"""

import json
import os
import socket
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from conftest import load_config
from iops.execution import run_registry as reg
from iops.execution.runner import IOPSRunner
from iops.main import main


def _now():
    return datetime.now().astimezone()


def _write_record(directory: Path, name: str, **fields) -> Path:
    """Drop a hand-made record into the registry directory."""
    directory.mkdir(parents=True, exist_ok=True)
    started = fields.pop("started_at", _now())
    data = {
        "schema": 1,
        "id": name,
        "status": "running",
        "benchmark": "bench",
        "run_dir": f"/scratch/{name}",
        "host": "elsewhere.cluster",
        "pid": 1,
        "started_at": started.isoformat(timespec="seconds"),
        "heartbeat_at": started.isoformat(timespec="seconds"),
        "ended_at": None,
        "progress": {"done": 0, "failed": 0, "total": 0},
    }
    for key, value in fields.items():
        data[key] = value.isoformat(timespec="seconds") if isinstance(value, datetime) else value
    path = directory / f"{name}.json"
    path.write_text(json.dumps(data))
    return path


def _dead_pid() -> int:
    """A PID that is not running (a reaped child's PID)."""
    import subprocess
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _make_registry(tmp_path, **kwargs):
    defaults = dict(benchmark_name="bench", run_dir=tmp_path / "run_001",
                    directory=tmp_path / "runs", heartbeat_interval=3600)
    defaults.update(kwargs)
    return reg.RunRegistry(**defaults)


def _read(registry):
    return json.loads(registry.path.read_text())


# ============================================================================ #
# Locations and environment
# ============================================================================ #

class TestLocations:

    def test_iops_state_dir_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("IOPS_STATE_DIR", str(tmp_path / "s"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "x"))
        assert reg.runs_dir() == tmp_path / "s" / "runs"

    def test_xdg_state_home(self, monkeypatch, tmp_path):
        monkeypatch.delenv("IOPS_STATE_DIR")
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "x"))
        assert reg.runs_dir() == tmp_path / "x" / "iops" / "runs"

    def test_default_is_local_state(self, monkeypatch, tmp_path):
        monkeypatch.delenv("IOPS_STATE_DIR")
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        assert reg.runs_dir() == tmp_path / ".local" / "state" / "iops" / "runs"

    @pytest.mark.parametrize("value,disabled", [
        ("1", True), ("yes", True), ("true", True),
        ("0", False), ("false", False), ("", False), ("no", False),
    ])
    def test_disable_switch(self, monkeypatch, value, disabled):
        monkeypatch.setenv("IOPS_NO_RUN_REGISTRY", value)
        assert reg.registry_disabled() is disabled

    def test_unset_switch_means_enabled(self, monkeypatch):
        monkeypatch.delenv("IOPS_NO_RUN_REGISTRY", raising=False)
        assert reg.registry_disabled() is False

    def test_short_host(self):
        assert reg.short_host("login02.cluster.example.org") == "login02"
        assert reg.short_host("node") == "node"


# ============================================================================ #
# Record lifecycle
# ============================================================================ #

class TestLifecycle:

    def test_start_writes_running_record(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STY", "4242.iops")
        monkeypatch.setenv("SLURM_JOB_ID", "81234")
        r = _make_registry(tmp_path, config_file=tmp_path / "c.yaml", executor="slurm",
                           iops_version="9.9")
        r.start()
        try:
            data = _read(r)
        finally:
            r.finish("completed")
        assert data["status"] == "running"
        assert data["benchmark"] == "bench"
        assert data["run_dir"] == str((tmp_path / "run_001").resolve())
        assert data["config"] == str((tmp_path / "c.yaml").resolve())
        assert data["host"] == socket.gethostname()
        assert data["pid"] == os.getpid()
        assert data["screen"] == "4242.iops"
        assert data["slurm_job_id"] == "81234"
        assert data["executor"] == "slurm"
        assert data["iops_version"] == "9.9"
        assert data["ended_at"] is None

    def test_record_ids_are_unique_within_a_process(self, tmp_path):
        a, b = _make_registry(tmp_path), _make_registry(tmp_path)
        assert a.path != b.path

    def test_progress_and_finish(self, tmp_path):
        r = _make_registry(tmp_path)
        r.start()
        for status in ("SUCCEEDED", "FAILED", "ERROR", "SKIPPED"):
            r.record_test(status, total=10)
        r.finish("interrupted", total=10)
        data = _read(r)
        assert data["progress"] == {"done": 4, "failed": 2, "total": 10}
        assert data["status"] == "interrupted"
        assert data["ended_at"] is not None

    def test_progress_writes_are_throttled(self, tmp_path):
        r = _make_registry(tmp_path)  # 1h interval
        r.start()
        r.record_test("SUCCEEDED", total=5)
        assert _read(r)["progress"]["done"] == 0
        r.finish("completed")
        assert _read(r)["progress"]["done"] == 1

    def test_unthrottled_progress_is_written(self, tmp_path):
        r = _make_registry(tmp_path, heartbeat_interval=0)
        r._last_write = -1  # first write after start already happened
        r.directory.mkdir(parents=True)
        r.record_test("SUCCEEDED", total=5)
        assert _read(r)["progress"]["done"] == 1

    def test_heartbeat_thread_refreshes(self, tmp_path):
        r = _make_registry(tmp_path, heartbeat_interval=0.05)
        r.start()
        try:
            first = _read(r)["heartbeat_at"]
            deadline = time.time() + 5
            while _read(r)["heartbeat_at"] == first and time.time() < deadline:
                time.sleep(0.1)
            assert _read(r)["heartbeat_at"] != first
        finally:
            r.finish("completed")
        assert not r._thread.is_alive()

    def test_finish_is_idempotent_and_freezes_progress(self, tmp_path):
        r = _make_registry(tmp_path)
        r.start()
        r.finish("completed")
        r.finish("crashed")
        r.record_test("FAILED")
        data = _read(r)
        assert data["status"] == "completed"
        assert data["progress"]["failed"] == 0

    def test_unknown_outcome_maps_to_completed(self, tmp_path):
        r = _make_registry(tmp_path)
        r.start()
        r.finish("whatever")
        assert _read(r)["status"] == "completed"

    def test_unwritable_directory_is_harmless(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        r = _make_registry(tmp_path, directory=blocker / "runs")
        r.start()
        r.record_test("SUCCEEDED")
        r.finish("completed")
        assert not (blocker / "runs").exists()


# ============================================================================ #
# Liveness
# ============================================================================ #

class TestLiveness:

    def _state(self, tmp_path, **fields):
        _write_record(tmp_path, "r", **fields)
        (entry,) = reg.list_runs(tmp_path)
        return entry

    def test_local_live_pid_is_running(self, tmp_path):
        e = self._state(tmp_path, host=socket.gethostname(), pid=os.getpid(),
                        heartbeat_at=_now() - timedelta(days=3))
        assert e.state == "running" and e.local

    def test_local_dead_pid_is_lost(self, tmp_path):
        e = self._state(tmp_path, host=socket.gethostname(), pid=_dead_pid())
        assert e.state == "lost"

    def test_local_pid_reuse_is_lost(self, tmp_path, monkeypatch):
        monkeypatch.setattr(reg, "_proc_start_ticks", lambda pid: "200")
        e = self._state(tmp_path, host=socket.gethostname(), pid=os.getpid(), proc_start="100")
        assert e.state == "lost"

    def test_local_reboot_is_lost(self, tmp_path, monkeypatch):
        monkeypatch.setattr(reg, "_boot_id", lambda: "new-boot")
        e = self._state(tmp_path, host=socket.gethostname(), pid=os.getpid(), boot_id="old-boot")
        assert e.state == "lost"

    def test_remote_fresh_heartbeat_is_running(self, tmp_path):
        e = self._state(tmp_path, heartbeat_at=_now() - timedelta(seconds=10))
        assert e.state == "running" and not e.local

    def test_remote_late_heartbeat_is_stale(self, tmp_path):
        e = self._state(tmp_path, heartbeat_at=_now() - timedelta(seconds=reg.STALE_AFTER + 60))
        assert e.state == "stale" and e.active

    def test_remote_ancient_heartbeat_is_lost(self, tmp_path):
        e = self._state(tmp_path, heartbeat_at=_now() - timedelta(seconds=reg.LOST_AFTER + 60))
        assert e.state == "lost" and not e.active

    def test_ended_status_is_kept(self, tmp_path):
        e = self._state(tmp_path, status="fail_fast", ended_at=_now())
        assert e.state == "fail_fast" and not e.active

    def test_corrupt_and_temp_files_are_ignored(self, tmp_path):
        _write_record(tmp_path, "good")
        (tmp_path / "bad.json").write_text("{not json")
        (tmp_path / "list.json").write_text("[1, 2]")
        (tmp_path / "good.json.abc.tmp").write_text("{}")
        assert [e["id"] for e in reg.list_runs(tmp_path)] == ["good"]

    def test_missing_directory_lists_nothing(self, tmp_path):
        assert reg.list_runs(tmp_path / "nope") == []

    def test_newest_first(self, tmp_path):
        _write_record(tmp_path, "old", started_at=_now() - timedelta(hours=2))
        _write_record(tmp_path, "new", started_at=_now())
        assert [e["id"] for e in reg.list_runs(tmp_path)] == ["new", "old"]


# ============================================================================ #
# Pruning
# ============================================================================ #

class TestPrune:

    def test_removes_only_old_ended_and_lost(self, tmp_path):
        old = _now() - timedelta(days=reg.RETENTION_DAYS + 1)
        _write_record(tmp_path, "old_done", status="completed", started_at=old, ended_at=old)
        _write_record(tmp_path, "new_done", status="completed", ended_at=_now())
        _write_record(tmp_path, "old_lost", started_at=old, heartbeat_at=old)
        _write_record(tmp_path, "stale", heartbeat_at=_now() - timedelta(hours=1))
        _write_record(tmp_path, "live", heartbeat_at=_now())
        assert reg.prune(tmp_path) == 2
        assert sorted(p.stem for p in tmp_path.glob("*.json")) == ["live", "new_done", "stale"]

    def test_cap_drops_oldest_ended_first(self, tmp_path):
        for i in range(5):
            _write_record(tmp_path, f"done{i}", status="completed",
                          started_at=_now() - timedelta(minutes=10 - i), ended_at=_now())
        _write_record(tmp_path, "live", started_at=_now() - timedelta(hours=1))
        assert reg.prune(tmp_path, max_records=3) == 3
        assert sorted(p.stem for p in tmp_path.glob("*.json")) == ["done3", "done4", "live"]

    def test_old_temp_files_are_removed(self, tmp_path):
        tmp = tmp_path / "x.json.123.tmp"
        tmp.write_text("{}")
        old = time.time() - 7200
        os.utime(tmp, (old, old))
        fresh = tmp_path / "y.json.456.tmp"
        fresh.write_text("{}")
        reg.prune(tmp_path)
        assert not tmp.exists() and fresh.exists()

    def test_start_prunes(self, tmp_path):
        old = _now() - timedelta(days=reg.RETENTION_DAYS + 1)
        _write_record(tmp_path / "runs", "old_done", status="completed", started_at=old, ended_at=old)
        r = _make_registry(tmp_path)
        r.start()
        r.finish("completed")
        assert not (tmp_path / "runs" / "old_done.json").exists()


# ============================================================================ #
# Rendering
# ============================================================================ #

class TestRendering:

    def _entry(self, tmp_path, **fields):
        _write_record(tmp_path, "r", **fields)
        return reg.list_runs(tmp_path)[0]

    def test_remote_screen_hint(self, tmp_path):
        e = self._entry(tmp_path, screen="99.iops")
        assert reg.reattach_hint(e) == "ssh elsewhere && screen -r 99.iops"

    def test_remote_tmux_hint(self, tmp_path):
        e = self._entry(tmp_path, tmux="bench")
        assert reg.reattach_hint(e) == "ssh elsewhere && tmux attach -t bench"

    def test_remote_without_multiplexer_suggests_ssh(self, tmp_path):
        assert reg.reattach_hint(self._entry(tmp_path)) == "ssh elsewhere"

    def test_local_without_multiplexer_has_no_hint(self, tmp_path):
        e = self._entry(tmp_path, host=socket.gethostname(), pid=os.getpid())
        assert reg.reattach_hint(e) is None

    def test_slurm_job_skips_ssh(self, tmp_path):
        assert reg.reattach_hint(self._entry(tmp_path, slurm_job_id="7")) is None

    def test_format_runs(self, tmp_path):
        e = self._entry(tmp_path, benchmark="IOR scaling", screen="99.iops",
                        progress={"done": 3, "failed": 1, "total": 8},
                        heartbeat_at=_now() - timedelta(seconds=reg.STALE_AFTER + 60))
        text = reg.format_runs([e])
        assert "IOR scaling  [stale (no heartbeat for" in text
        assert "run dir : /scratch/r" in text
        assert "progress 3/8 (1 failed)" in text
        assert "attach  : ssh elsewhere && screen -r 99.iops" in text


# ============================================================================ #
# Runner integration
# ============================================================================ #

def _make_args(**overrides):
    args = Mock()
    args.use_cache = False
    args.cache_only = False
    args.log_level = "WARNING"
    args.max_core_hours = None
    args.time_estimate = None
    args.parallel = None
    args.fail_fast = False
    args.no_hooks = False
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


class TestRunnerIntegration:

    def test_run_is_recorded(self, sample_config_file):
        cfg = load_config(sample_config_file)
        runner = IOPSRunner(cfg, _make_args(config_file=sample_config_file))
        runner.run()
        entries = reg.list_runs()
        assert len(entries) == 1
        data = entries[0].data
        assert data["status"] == "completed"
        assert data["run_dir"] == str(Path(cfg.benchmark.workdir).resolve())
        assert data["config"] == str(Path(sample_config_file).resolve())
        assert data["progress"]["done"] == data["progress"]["total"] > 0
        assert runner.run_registry is None

    def test_disabled_by_env(self, sample_config_file, monkeypatch):
        monkeypatch.setenv("IOPS_NO_RUN_REGISTRY", "1")
        IOPSRunner(load_config(sample_config_file), _make_args()).run()
        assert reg.list_runs() == []

    def test_crash_is_recorded(self, sample_config_file):
        runner = IOPSRunner(load_config(sample_config_file), _make_args())
        with patch.object(runner, "_run_sequential", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError):
                runner.run()
        assert reg.list_runs()[0].state == "crashed"


# ============================================================================ #
# CLI
# ============================================================================ #

def _run_cli(argv):
    with patch.object(sys, "argv", ["iops"] + argv):
        return main()


class TestWhereCli:

    def test_no_runs(self, capsys):
        assert _run_cli(["where"]) is None
        assert "No runs recorded" in capsys.readouterr().out

    def test_lists_active_only_by_default(self, capsys):
        d = reg.runs_dir()
        _write_record(d, "live", benchmark="alpha")
        _write_record(d, "done", benchmark="beta", status="completed", ended_at=_now())
        _run_cli(["where"])
        out = capsys.readouterr().out
        assert "alpha" in out and "beta" not in out
        _run_cli(["where", "--all"])
        out = capsys.readouterr().out
        assert "alpha" in out and "beta" in out

    def test_no_active_shows_most_recent(self, capsys):
        _write_record(reg.runs_dir(), "done", benchmark="beta", status="completed", ended_at=_now())
        _run_cli(["where"])
        out = capsys.readouterr().out
        assert "No active runs" in out and "beta" in out

    def test_name_filter(self, capsys):
        d = reg.runs_dir()
        _write_record(d, "a", benchmark="IOR scaling")
        _write_record(d, "b", benchmark="HDF5 sweep")
        _run_cli(["where", "ior"])
        out = capsys.readouterr().out
        assert "IOR scaling" in out and "HDF5" not in out

    def test_path_prefers_active(self, capsys):
        d = reg.runs_dir()
        _write_record(d, "live", started_at=_now() - timedelta(hours=1))
        _write_record(d, "done", status="completed", ended_at=_now())
        _run_cli(["where", "-q"])
        assert capsys.readouterr().out.strip() == "/scratch/live"

    def test_path_without_match_fails(self, capsys):
        assert _run_cli(["where", "-q"]) == 1
        assert capsys.readouterr().out == ""

    def test_json(self, capsys):
        _write_record(reg.runs_dir(), "live")
        _run_cli(["where", "--json"])
        (item,) = json.loads(capsys.readouterr().out)
        assert item["id"] == "live" and item["state"] == "running"
        assert item["record_file"].endswith("live.json")

    def test_prune(self, capsys):
        old = _now() - timedelta(days=reg.RETENTION_DAYS + 1)
        _write_record(reg.runs_dir(), "old", status="completed", started_at=old, ended_at=old)
        _run_cli(["where", "--prune"])
        assert "Removed 1 record(s)" in capsys.readouterr().out

    def test_does_not_create_log_file(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        _run_cli(["where"])
        assert not (tmp_path / "iops.log").exists()
