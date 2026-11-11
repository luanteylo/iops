"""Per-user registry of IOPS runs, so ``iops where`` can find them again.

People lose track of where a long benchmark is running: which run folder it
writes to and, on clusters, which login node it was started from (login
aliases often load-balance, so the next ssh lands on another node). Every
``iops run`` therefore drops a small JSON record describing itself into a
per-user state directory, refreshes it while running, and marks it finished
at the end.

Layout and concurrency:

* Records live in ``$IOPS_STATE_DIR/runs/`` (default
  ``$XDG_STATE_HOME/iops/runs/``, i.e. ``~/.local/state/iops/runs/``). The home
  directory is normally shared between the login nodes of a cluster, which is
  what lets ``iops where`` on one node see runs started on another.
* One file per run, written only by the process that owns it, always through
  an atomic replace. There is no shared file and no locking, since ``flock``
  and SQLite locking are unreliable on NFS homes.
* Liveness: on the same host the PID is checked directly (plus the process
  start time on Linux, against PID reuse). From another host only the
  heartbeat age can tell, so a background thread refreshes it periodically.

Cleanup is opportunistic: every ``iops run`` and ``iops where`` prunes ended
records older than ``RETENTION_DAYS`` and caps the number of files kept.

Environment variables:

* ``IOPS_STATE_DIR``: directory replacing ``$XDG_STATE_HOME/iops``.
* ``IOPS_NO_RUN_REGISTRY``: set to a truthy value to stop ``iops run`` from
  writing records (``iops where`` still reads existing ones).

The registry is a convenience: every failure to write it is swallowed and
logged at debug level, so it can never break a benchmark.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from iops.fileutils import atomic_write_json

SCHEMA_VERSION = 1

# Seconds between background heartbeats while a run is alive.
HEARTBEAT_INTERVAL = 60.0
# A running record whose heartbeat is older than this is shown as stale.
STALE_AFTER = 5 * HEARTBEAT_INTERVAL
# A stale record older than this is considered lost (process gone for good).
LOST_AFTER = 24 * 3600.0
# Ended (or lost) records older than this are pruned.
RETENTION_DAYS = 30
# Hard cap on the number of records kept, oldest ended ones go first.
MAX_RECORDS = 200

# Statuses written by the runner.
RUNNING = "running"
ENDED_STATUSES = ("completed", "interrupted", "crashed", "fail_fast", "budget_exceeded")
# Statuses only computed when reading.
STALE = "stale"
LOST = "lost"

_FAILED_TEST_STATUSES = ("FAILED", "ERROR")
_FALSY = ("", "0", "false", "no", "off")

_log = logging.getLogger("iops")


# --------------------------------------------------------------------------- #
# Locations and environment
# --------------------------------------------------------------------------- #

def state_dir() -> Path:
    """Root of the per-user IOPS state (honours IOPS_STATE_DIR, XDG_STATE_HOME)."""
    override = os.environ.get("IOPS_STATE_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")
    return Path(base).expanduser() / "iops"


def runs_dir() -> Path:
    """Directory holding one JSON record per run."""
    return state_dir() / "runs"


def registry_disabled() -> bool:
    """True when IOPS_NO_RUN_REGISTRY asks runs not to be recorded."""
    return os.environ.get("IOPS_NO_RUN_REGISTRY", "").strip().lower() not in _FALSY


def short_host(name: Optional[str] = None) -> str:
    """Hostname without the domain, so 'login02' and 'login02.cluster' match."""
    name = name if name is not None else socket.gethostname()
    return (name or "").split(".")[0]


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


# --------------------------------------------------------------------------- #
# Process identity (guards against PID reuse on the same host)
# --------------------------------------------------------------------------- #

def _boot_id() -> Optional[str]:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _proc_start_ticks(pid: int) -> Optional[str]:
    """Start time of a process in clock ticks since boot (Linux only)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # The command name (field 2) may contain spaces; fields resume after ')'.
    rest = stat.rsplit(")", 1)[-1].split()
    # rest[0] is field 3 (state); starttime is field 22.
    return rest[19] if len(rest) > 19 else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Terminal multiplexer detection (tells the user how to reattach)
# --------------------------------------------------------------------------- #

def _detect_session() -> Dict[str, Optional[str]]:
    screen = os.environ.get("STY") or None
    tmux = None
    if os.environ.get("TMUX"):
        try:
            out = subprocess.run(
                ["tmux", "display-message", "-p", "#S"],
                capture_output=True, text=True, timeout=2,
            )
            tmux = out.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            tmux = None
    return {"screen": screen, "tmux": tmux}


# --------------------------------------------------------------------------- #
# Writer, used by the runner
# --------------------------------------------------------------------------- #

class RunRegistry:
    """Owns the record of one run: start, heartbeat, per-test progress, finish.

    Thread-safe: the runner records tests from the main thread while a daemon
    thread refreshes the heartbeat. All public methods swallow errors.
    """

    def __init__(
        self,
        *,
        benchmark_name: str,
        run_dir: Path,
        config_file: Optional[Path] = None,
        executor: Optional[str] = None,
        iops_version: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
        directory: Optional[Path] = None,
    ):
        self.logger = logger or _log
        self.heartbeat_interval = heartbeat_interval
        self.directory = Path(directory) if directory is not None else runs_dir()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_write = 0.0
        self._ended = False

        started = _now()
        host = socket.gethostname()
        pid = os.getpid()
        # The random suffix keeps two runners started by one process in the
        # same second (tests, Studio) from sharing a file.
        self.run_id = (
            f"{started.strftime('%Y%m%dT%H%M%S')}-{short_host(host)}-{pid}-{os.urandom(2).hex()}"
        )
        self.path = self.directory / f"{self.run_id}.json"

        cwd = None
        try:
            cwd = os.getcwd()
        except OSError:
            pass

        self.record: Dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "id": self.run_id,
            "status": RUNNING,
            "benchmark": benchmark_name,
            "run_dir": str(Path(run_dir).resolve()),
            "config": str(Path(config_file).resolve()) if config_file else None,
            "cwd": cwd,
            "host": host,
            "pid": pid,
            "proc_start": _proc_start_ticks(pid),
            "boot_id": _boot_id(),
            "user": os.environ.get("USER") or os.environ.get("LOGNAME"),
            "executor": executor,
            "slurm_job_id": os.environ.get("SLURM_JOB_ID") or None,
            **_detect_session(),
            "iops_version": iops_version,
            "started_at": _iso(started),
            "heartbeat_at": _iso(started),
            "ended_at": None,
            "progress": {"done": 0, "failed": 0, "total": 0},
        }

    # -- lifecycle --------------------------------------------------------- #

    def start(self) -> None:
        """Write the initial record, prune old ones, start the heartbeat."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.logger.debug(f"Run registry disabled, cannot create {self.directory}: {e}")
            return
        prune(directory=self.directory)
        with self._lock:
            self._write_locked()
        self._thread = threading.Thread(
            target=self._heartbeat_loop, name="iops-run-registry", daemon=True
        )
        self._thread.start()
        self.logger.debug(f"Run registry: {self.path}")

    def record_test(self, status: str, total: Optional[int] = None) -> None:
        """Count one concluded test. Writes at most once per heartbeat interval."""
        with self._lock:
            if self._ended:
                return
            progress = self.record["progress"]
            progress["done"] += 1
            if status in _FAILED_TEST_STATUSES:
                progress["failed"] += 1
            if total:
                progress["total"] = int(total)
            if time.monotonic() - self._last_write >= self.heartbeat_interval:
                self._write_locked()

    def set_total(self, total: int) -> None:
        with self._lock:
            if total:
                self.record["progress"]["total"] = int(total)

    def finish(self, outcome: str, total: Optional[int] = None) -> None:
        """Mark the run ended and stop the heartbeat."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            if self._ended:
                return
            self._ended = True
            if total:
                self.record["progress"]["total"] = int(total)
            self.record["status"] = outcome if outcome in ENDED_STATUSES else "completed"
            self.record["ended_at"] = _iso(_now())
            self._write_locked()

    # -- internals --------------------------------------------------------- #

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_interval):
            with self._lock:
                if self._ended:
                    return
                self._write_locked()

    def _write_locked(self) -> None:
        self.record["heartbeat_at"] = _iso(_now())
        try:
            atomic_write_json(self.path, self.record, indent=2)
            self._last_write = time.monotonic()
        except Exception as e:  # never let the registry break a run
            self.logger.debug(f"Run registry write failed ({self.path}): {e}")


# --------------------------------------------------------------------------- #
# Reader, used by `iops where`
# --------------------------------------------------------------------------- #

@dataclass
class RunEntry:
    """A record read back from disk, with its liveness resolved."""

    path: Path
    data: Dict[str, Any]
    state: str                       # running, stale, lost, or an ended status
    age: Optional[float] = None      # seconds since start
    heartbeat_age: Optional[float] = None
    local: bool = False              # recorded on this host

    @property
    def active(self) -> bool:
        return self.state in (RUNNING, STALE)

    @property
    def started_at(self) -> Optional[datetime]:
        return _parse_iso(self.data.get("started_at"))

    def __getitem__(self, key: str) -> Any:
        return self.data.get(key)


def _resolve_state(data: Dict[str, Any], now: datetime, this_host: str) -> tuple:
    status = data.get("status") or RUNNING
    local = short_host(data.get("host") or "") == this_host
    hb = _parse_iso(data.get("heartbeat_at"))
    hb_age = (now - hb).total_seconds() if hb else None

    if status != RUNNING:
        return status, local, hb_age

    if local:
        pid = data.get("pid")
        if not isinstance(pid, int) or not _pid_alive(pid):
            return LOST, local, hb_age
        boot = data.get("boot_id")
        if boot and _boot_id() and boot != _boot_id():
            return LOST, local, hb_age  # host rebooted, PID belongs to someone else
        recorded = data.get("proc_start")
        current = _proc_start_ticks(pid)
        if recorded and current and recorded != current:
            return LOST, local, hb_age  # PID reused by another process
        return RUNNING, local, hb_age

    if hb_age is None or hb_age > LOST_AFTER:
        return LOST, local, hb_age
    if hb_age > STALE_AFTER:
        return STALE, local, hb_age
    return RUNNING, local, hb_age


def list_runs(directory: Optional[Path] = None, now: Optional[datetime] = None) -> List[RunEntry]:
    """All readable records, newest first."""
    directory = Path(directory) if directory is not None else runs_dir()
    now = now or _now()
    this_host = short_host()
    entries: List[RunEntry] = []
    try:
        files = list(directory.glob("*.json"))
    except OSError:
        return []
    for path in files:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        state, local, hb_age = _resolve_state(data, now, this_host)
        started = _parse_iso(data.get("started_at"))
        entries.append(RunEntry(
            path=path, data=data, state=state, local=local, heartbeat_age=hb_age,
            age=(now - started).total_seconds() if started else None,
        ))
    entries.sort(key=lambda e: e.data.get("started_at") or "", reverse=True)
    return entries


def prune(
    directory: Optional[Path] = None,
    retention_days: float = RETENTION_DAYS,
    max_records: int = MAX_RECORDS,
    now: Optional[datetime] = None,
) -> int:
    """Delete old ended or lost records. Returns how many were removed.

    Running and stale records are never removed: a stale one may just be a
    run on another node whose heartbeat is late.
    """
    now = now or _now()
    entries = list_runs(directory, now=now)
    cutoff = now - timedelta(days=retention_days)
    removable = [e for e in entries if not e.active]

    doomed = []
    for e in removable:
        ref = _parse_iso(e.data.get("ended_at")) or _parse_iso(e.data.get("heartbeat_at")) or e.started_at
        if ref is None or ref < cutoff:
            doomed.append(e)

    # Enforce the cap on what survives the age rule, dropping the oldest ended ones.
    survivors = [e for e in entries if e not in doomed]
    excess = len(survivors) - max_records
    if excess > 0:
        for e in reversed([s for s in survivors if not s.active]):
            if excess <= 0:
                break
            doomed.append(e)
            excess -= 1

    removed = 0
    for e in doomed:
        try:
            e.path.unlink()
            removed += 1
        except OSError:
            pass

    # Leftover temp files from writers killed mid-write.
    directory = Path(directory) if directory is not None else runs_dir()
    try:
        for tmp in directory.glob("*.tmp"):
            try:
                if time.time() - tmp.stat().st_mtime > 3600:
                    tmp.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return removed


# --------------------------------------------------------------------------- #
# Rendering for `iops where`
# --------------------------------------------------------------------------- #

def _fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"


def _fmt_progress(data: Dict[str, Any]) -> str:
    p = data.get("progress") or {}
    done, total, failed = p.get("done", 0), p.get("total", 0), p.get("failed", 0)
    text = f"{done}/{total}" if total else f"{done} done"
    if failed:
        text += f" ({failed} failed)"
    return text


def reattach_hint(entry: RunEntry) -> Optional[str]:
    """Shell steps to get back to the terminal running this entry, if known."""
    data = entry.data
    steps = []
    if not entry.local and data.get("host") and not data.get("slurm_job_id"):
        steps.append(f"ssh {short_host(data['host'])}")
    if data.get("screen"):
        steps.append(f"screen -r {data['screen']}")
    elif data.get("tmux"):
        steps.append(f"tmux attach -t {data['tmux']}")
    return " && ".join(steps) or None


def format_runs(entries: List[RunEntry]) -> str:
    """Human-readable listing, one block per run."""
    lines = []
    for e in entries:
        d = e.data
        state = e.state
        if state == STALE:
            state = f"stale (no heartbeat for {_fmt_duration(e.heartbeat_age)})"
        where = short_host(d.get("host") or "?")
        if d.get("slurm_job_id"):
            where += f" (job {d['slurm_job_id']})"
        lines.append(f"{d.get('benchmark') or '?'}  [{state}]")
        lines.append(f"  run dir : {d.get('run_dir')}")
        lines.append(f"  host    : {where}, pid {d.get('pid')}")
        lines.append(f"  started : {_fmt_duration(e.age)} ago, progress {_fmt_progress(d)}")
        if d.get("config"):
            lines.append(f"  config  : {d['config']}")
        hint = reattach_hint(e) if e.active else None
        if hint:
            lines.append(f"  attach  : {hint}")
        lines.append("")
    return "\n".join(lines).rstrip()


def entry_to_json(entry: RunEntry) -> Dict[str, Any]:
    out = dict(entry.data)
    out["state"] = entry.state
    out["record_file"] = str(entry.path)
    return out
