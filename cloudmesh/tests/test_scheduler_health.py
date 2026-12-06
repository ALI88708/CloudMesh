"""Real load distribution and server health for CloudMesh 5.1.

Static CPU/RAM snapshots always selected the same "best" server and kept
sending work to a server that was already failing. These tests pin the new
behavior: least-active selection with round-robin ties, a persistent circuit
breaker, automatic failover, and an operator-visible `cm server status`.
"""

import json
import sys
import threading
import time
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.health import ServerHealthStore
from core.scheduler import TaskScheduler


class _Manager:
    def __init__(self, outcomes=None, gate=None):
        """Serve canned per-server outcomes and record every execution."""
        self.outcomes = outcomes or {}
        self.gate = gate
        self.calls = []
        self._lock = threading.Lock()

    def list_servers(self):
        """Return every configured server in stable order."""
        return list(self.outcomes)

    def execute(self, name, command, timeout=None):
        """Record and return the configured result for one server."""
        with self._lock:
            self.calls.append(name)
        if self.gate and name == "web-1":
            started, release = self.gate
            started.set()
            release.wait(timeout=3)
        outcome = self.outcomes[name]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _Monitor:
    def __init__(self, weights):
        """Return fixed resource weights without network calls."""
        self.weights = weights

    def get_all_metrics(self, name):
        """Return a marker consumed by calculate_weight."""
        return {"weight": self.weights[name]}

    def calculate_weight(self, metrics):
        """Return the configured weight."""
        return metrics["weight"]


def _success(stdout="ok"):
    """Return a successful SSH result."""
    return {"exit_code": 0, "stdout": stdout, "stderr": ""}


def _failure(stderr="boom"):
    """Return a failed SSH result."""
    return {"exit_code": 1, "stdout": "", "stderr": stderr}


def _scheduler(outcomes, weights=None, health=None):
    """Build a scheduler with no real network or monitor dependencies."""
    manager = _Manager(outcomes)
    weights = weights or {name: 50 for name in outcomes}
    return TaskScheduler(manager, _Monitor(weights), health_store=health), manager


# --- persistent health ------------------------------------------------------


def test_circuit_opens_after_three_failures_and_survives_reload(tmp_path):
    """A failing server stays out of rotation in the next CLI process."""
    health = ServerHealthStore(tmp_path)
    for index in range(3):
        health.record_failure("web-1", "boom", latency=0.1, now=1000 + index)

    reloaded = ServerHealthStore(tmp_path)
    assert reloaded.is_available("web-1", now=1002) is False
    entry = reloaded.snapshot(now=1002)["web-1"]
    assert entry["state"] == "open"
    assert entry["failures"] == 3
    assert entry["last_error"] == "boom"


def test_circuit_reopens_after_its_cooldown(tmp_path):
    """Cooldown expiry lets a recovered server receive work again."""
    health = ServerHealthStore(tmp_path)
    for _ in range(3):
        health.record_failure("web-1", "boom", now=1000)

    assert health.is_available("web-1", now=1059) is False
    assert health.is_available("web-1", now=1060) is True
    assert health.snapshot(now=1060)["web-1"]["state"] == "half-open"


def test_success_resets_the_failure_streak(tmp_path):
    """One confirmed success closes the circuit and clears old failures."""
    health = ServerHealthStore(tmp_path)
    health.record_failure("web-1", "first", now=1000)
    health.record_failure("web-1", "second", now=1001)

    health.record_success("web-1", latency=0.25, now=1002)

    entry = health.snapshot(now=1002)["web-1"]
    assert entry["failures"] == 0
    assert entry["state"] == "closed"
    assert entry["last_latency_ms"] == 250.0


# --- least-active and round robin ------------------------------------------


def test_run_on_best_avoids_the_server_with_active_work():
    """Free resources do not matter when the server is already executing."""
    started, release = threading.Event(), threading.Event()
    manager = _Manager(
        {"web-1": _success("one"), "web-2": _success("two")},
        gate=(started, release),
    )
    scheduler = TaskScheduler(
        manager, _Monitor({"web-1": 100, "web-2": 10})
    )

    first = threading.Thread(target=scheduler.run_on_best, args=("uptime",))
    first.start()
    assert started.wait(timeout=2)
    try:
        second = scheduler.run_on_best("uptime")
    finally:
        release.set()
        first.join(timeout=3)

    assert second["success"] is True
    assert second["server"] == "web-2"


def test_equal_servers_rotate_instead_of_reusing_the_first():
    """Round-robin ties prevent one idle server receiving every command."""
    scheduler, _ = _scheduler({"web-1": _success(), "web-2": _success()})

    selected = [scheduler.run_on_best("uptime")["server"] for _ in range(2)]

    assert selected == ["web-1", "web-2"]


def test_an_open_circuit_is_skipped_by_best_server_selection():
    """Repeated failures remove even the highest-weight server."""
    scheduler, manager = _scheduler(
        {"web-1": _failure(), "web-2": _success()},
        weights={"web-1": 100, "web-2": 10},
    )

    for _ in range(3):
        scheduler.run_on_best("uptime")
    result = scheduler.run_on_best("uptime")

    assert result["server"] == "web-2"
    assert manager.calls == ["web-1", "web-1", "web-1", "web-2"]


def test_failover_tries_the_next_available_server():
    """A command does not fail the whole run when one target is unhealthy."""
    scheduler, _ = _scheduler({"web-1": _failure(), "web-2": _success()})

    result = scheduler.run_on_best_with_failover("uptime", max_retries=2)

    assert result["success"] is True
    assert result["server"] == "web-2"
    assert result["attempts"] == 2


def test_distribute_marks_an_open_circuit_as_skipped_without_executing():
    """Fleet output is honest about a target that was not contacted."""
    health = ServerHealthStore()
    for _ in range(3):
        health.record_failure("web-1", "boom")
    scheduler, manager = _scheduler(
        {"web-1": _success(), "web-2": _success()}, health=health
    )

    results = scheduler.distribute_command("uptime")

    assert results["web-1"]["success"] is False
    assert results["web-1"]["skipped"] is True
    assert results["web-2"]["success"] is True
    assert manager.calls == ["web-2"]


def test_active_count_returns_to_zero_after_execution():
    """Completed work must not leak into the next placement decision."""
    scheduler, _ = _scheduler({"web-1": _success()})

    scheduler.run_on_best("uptime")

    assert scheduler.active_load()["web-1"] == 0


# --- server status ----------------------------------------------------------


def test_server_status_json_exposes_health_and_active_load(monkeypatch, capsys):
    """Operators can see why a server is or is not receiving work."""
    import main as cloudmesh_main

    health = ServerHealthStore()
    health.record_failure("web-1", "boom", now=time.time())
    scheduler, _ = _scheduler(
        {"web-1": _success(), "web-2": _success()}, health=health
    )
    scheduler._active["web-1"] = 2
    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (None, None, None, scheduler) + (None,) * 7,
    )

    cloudmesh_main.cmd_server_status(Namespace(name=None, as_json=True))

    payload = json.loads(capsys.readouterr().out)
    assert payload["web-1"]["active"] == 2
    assert payload["web-1"]["failures"] == 1
    assert payload["web-1"]["last_error"] == "boom"
    assert payload["web-2"]["state"] == "closed"


def test_server_status_parser_accepts_name_and_json():
    """`cm server status [-n NAME] [--json]` reaches the handler."""
    import main as cloudmesh_main

    parser = cloudmesh_main.build_parser()
    args = parser.parse_args(["server", "status", "-n", "web-1", "--json"])

    assert args.action == "status"
    assert args.name == "web-1"
    assert args.as_json is True
