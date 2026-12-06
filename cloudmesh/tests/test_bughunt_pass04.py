import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cloudmesh import main as cloudmesh_main
from cloudmesh.core import (
    acl,
    dashboard,
    deploy,
    docker,
    logagg,
    plugins,
    releases,
    reshistory,
    ssh_util,
    watcher,
    webhooks,
)
from cloudmesh.core.cmdlog import CommandLog
from cloudmesh.core.ddos import DDoSProtection, PacketValidator, SlowlorisGuard
from cloudmesh.core.health import ServerHealthStore
from cloudmesh.core.history import HistoryManager
from cloudmesh.core.scheduler import TaskScheduler
from cloudmesh.core.service import ServiceMode
from cloudmesh.core.tui import InteractiveTUI
from cloudmesh.node import cloudmesh_node, cloudmesh_relay

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="POSIX sh required")
def test_bsd_stage_payload_preserves_all_state_files_and_guards_missing_pyproject(tmp_path):
    bsd_script = (REPO_ROOT / "cm_for-bsd.sh").read_text(encoding="utf-8")
    match = re.search(r"(stage_payload\(\)\s*\{.*?\n\})", bsd_script, re.DOTALL)
    assert match, "stage_payload() missing from cm_for-bsd.sh"
    stage_fn = match.group(1)

    project_dir = tmp_path / "install" / "project"
    cloudmesh_dir = project_dir / "cloudmesh"
    cloudmesh_dir.mkdir(parents=True)
    state_files = {
        ".node_keys.json": '{"node1": {"host": "10.0.0.2"}}',
        ".secret.key": "super-secret-fernet-key",
        "cloudmesh.db": "sqlite-bytes",
        "config.json": '{"servers": {"srv1": {"host": "10.0.0.3"}}}',
        ".relays.json": '{"1.2.3.4:9997": {"key": "rk"}}',
        ".node_relay.json": '{"node1": {"url": "1.2.3.4:9997"}}',
        ".server_health.json": '{"srv1": {"consecutive_failures": 2}}',
        ".node_drain.json": '{"node1": {"reason": "maint"}}',
        ".panic_pending.json": '{"pending": true}',
    }
    for name, content in state_files.items():
        (cloudmesh_dir / name).write_text(content, encoding="utf-8")

    # 1) Missing pyproject.toml must fail BEFORE wiping existing PROJECT_DIR.
    bad_src = tmp_path / "bad_src"
    (bad_src / "cloudmesh").mkdir(parents=True)
    harness_bad = f"""
set -eu
PROJECT_DIR={shlex_posix(str(project_dir))}
CLOUDMESH_DIR={shlex_posix(str(cloudmesh_dir))}
fail() {{ printf 'FAIL: %s\\n' "$*" >&2; }}
{stage_fn}
stage_payload {shlex_posix(str(bad_src))}
"""
    proc_bad = subprocess.run(["sh", "-c", harness_bad], check=False, capture_output=True, text=True)
    assert proc_bad.returncode != 0
    for name, content in state_files.items():
        assert (cloudmesh_dir / name).read_text(encoding="utf-8") == content

    # 2) Valid upgrade payload replaces code while preserving every state file.
    good_src = tmp_path / "good_src"
    (good_src / "cloudmesh").mkdir(parents=True)
    (good_src / "cloudmesh" / "marker.py").write_text("NEW = True\n", encoding="utf-8")
    (good_src / "pyproject.toml").write_text('[project]\nname = "cloudmesh"\n', encoding="utf-8")

    harness_ok = f"""
set -eu
PROJECT_DIR={shlex_posix(str(project_dir))}
CLOUDMESH_DIR={shlex_posix(str(cloudmesh_dir))}
fail() {{ printf 'FAIL: %s\\n' "$*" >&2; }}
{stage_fn}
stage_payload {shlex_posix(str(good_src))}
"""
    proc_ok = subprocess.run(["sh", "-c", harness_ok], check=False, capture_output=True, text=True)
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert (cloudmesh_dir / "marker.py").is_file()
    for name, content in state_files.items():
        assert (cloudmesh_dir / name).read_text(encoding="utf-8") == content


def shlex_posix(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def test_linux_and_windows_installers_include_new_runtime_state_files():
    linux_text = (REPO_ROOT / "cm_for-linux.sh").read_text(encoding="utf-8")
    win_text = (REPO_ROOT / "cm_for-windows.bat").read_text(encoding="utf-8")
    for fname in (".server_health.json", ".node_drain.json", ".panic_pending.json"):
        assert linux_text.count(fname) >= 2, f"{fname} missing from cm_for-linux.sh backup/restore"
        assert win_text.count(fname) >= 2, f"{fname} missing from cm_for-windows.bat backup/restore"


def test_node_agent_ddos_rejected_connection_does_not_underflow_slot(tmp_path):
    agent = cloudmesh_node.NodeAgent(auth_key="a" * 64, port=0)
    agent._ddos = DDoSProtection(rate_max=100, rate_window=60, conn_per_ip=1, conn_total=4)

    ip = "198.51.100.25"
    ok, _ = agent._ddos.check_connection(ip)
    assert ok is True
    assert agent._ddos.connection_limiter._per_ip[ip] == 1

    fake_conn = MagicMock()
    agent._handle(fake_conn, (ip, 54321))
    # Rejected second connection must NOT release the first connection's slot.
    assert agent._ddos.connection_limiter._per_ip[ip] == 1
    assert agent._ddos.connection_limiter._total == 1
    agent._ddos.release_connection(ip)
    assert agent._ddos.connection_limiter._per_ip[ip] == 0


def test_node_agent_malformed_auth_tripwire_and_pid_permission_error(tmp_path, monkeypatch):
    agent = cloudmesh_node.NodeAgent(auth_key="b" * 64, port=0)

    # Non-string auth sent over _handle must return Auth failed without TypeError.
    sent_msgs = []
    monkeypatch.setattr(agent, "_recv_msg", lambda _sock: {"action": "ping", "auth": 12345})
    monkeypatch.setattr(agent, "_send_msg", lambda _sock, msg: sent_msgs.append(msg))
    agent._handle(MagicMock(), ("198.51.100.88", 44444))
    assert sent_msgs and sent_msgs[-1]["message"] == "Auth failed"

    monkeypatch.setattr(cloudmesh_node, "BASE_DIR", tmp_path)
    monkeypatch.setattr(cloudmesh_node, "TRIPWIRE_KEYS_FILE", tmp_path / ".tripwire_keys.json")
    (tmp_path / ".tripwire_keys.json").write_text(
        json.dumps({"canary": {"key": "t" * 64}}), encoding="utf-8"
    )
    assert cloudmesh_node._check_tripwire(99999) == (False, None)
    assert cloudmesh_node._check_tripwire("t" * 64) == (True, "canary")

    cloudmesh_node._log_tripwire_breach("t" * 64, "203.0.113.9")
    breach_file = tmp_path / ".tripwire_log.json"
    assert breach_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(breach_file.stat().st_mode) == 0o600

    monkeypatch.setattr(cloudmesh_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        cloudmesh_node.os,
        "kill",
        lambda _pid, _sig: (_ for _ in ()).throw(PermissionError("owned by root")),
    )
    assert cloudmesh_node._is_running(4242) is True


def test_relay_server_rejected_connection_does_not_underflow_limiter_slot(tmp_path):
    cloudmesh_relay.init_relay(tmp_path / "relay.json", bind="127.0.0.1", port=0)
    cfg = cloudmesh_relay.RelayConfig.load(tmp_path / "relay.json")
    server = cloudmesh_relay.RelayServer(cfg)
    server._limiter = cloudmesh_relay._HandshakeLimiter(concurrent=1)
    ip = "198.51.100.77"
    assert server._limiter.check(ip) is True
    assert server._limiter._active[ip] == 1

    raw_sock = MagicMock()
    server._serve_client(raw_sock, (ip, 50000))
    # Rejected connection must not decrement the live connection slot.
    assert server._limiter._active[ip] == 1
    server._limiter.release(ip)
    assert server._limiter._active[ip] == 0


def test_scheduler_distribution_plan_empty_and_all_open_circuits_never_hang(tmp_path, capsys, monkeypatch):
    health = ServerHealthStore(base_dir=tmp_path)
    server_mgr = MagicMock()
    monitor = MagicMock()

    # Case 1: 0 configured servers
    server_mgr.list_servers.return_value = {}
    monitor.get_all_metrics.return_value = {}
    sched = TaskScheduler(server_mgr, monitor, health_store=health)
    assert sched.get_distribution_plan(["t1", "t2", "t3"]) == {}

    # Case 2: Configured servers exist, all circuits open
    server_mgr.list_servers.return_value = {"srv1": {"host": "10.0.0.1"}}
    for _ in range(3):
        health.record_failure("srv1", "ssh timeout")
    assert health.is_available("srv1") is False
    assert sched.get_distribution_plan(["t1", "t2"]) == {}
    # Open-circuit servers must not trigger SSH metric probes!
    monitor.get_server_metrics.assert_not_called()

    # CLI `cm plan` must print a clear warning instead of crashing or hanging.
    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (None, None, None, sched) + (None,) * 7,
    )
    cloudmesh_main.cmd_plan(argparse.Namespace(tasks=3, names=None))
    out = capsys.readouterr().out
    assert "circuit-open" in out or "No servers" in out


def test_scheduler_skips_open_circuit_in_slice_files_and_forwards_timeout(tmp_path):
    health = ServerHealthStore(base_dir=tmp_path)
    for _ in range(3):
        health.record_failure("dead", "down")

    server_mgr = MagicMock()
    server_mgr.list_servers.return_value = {
        "dead": {"host": "10.0.0.9"},
        "good": {"host": "10.0.0.2"},
    }
    calls = []

    def fake_exec(name, cmd, timeout=30):
        calls.append((name, cmd, timeout))
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}

    server_mgr.execute.side_effect = fake_exec
    monitor = MagicMock()
    sample_metrics = {
        "cpu_percent": 10.0,
        "ram": {"free_gb": 8.0, "percent": 20.0},
        "disk": {"free_gb": 50.0, "percent": 30.0},
    }
    monitor.get_all_metrics.return_value = sample_metrics
    monitor.calculate_weight.return_value = 85.0
    sched = TaskScheduler(server_mgr, monitor, health_store=health)

    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f1.write_text("hello", encoding="utf-8")
    f2.write_text("world!", encoding="utf-8")
    plan = sched.slice_files([str(f1), str(f2)])
    assert list(plan.keys()) == ["good"]
    monitor.get_all_metrics.assert_called_with("good")

    res1 = sched.run_on_best("echo 1", timeout=19)
    assert res1["server"] == "good"
    res2 = sched.run_on_best_with_failover("echo 2", max_retries=-5, timeout=23)
    assert res2["success"] is True
    assert ("good", "echo 1", 19) in calls
    assert ("good", "echo 2", 23) in calls


def test_cmd_run_best_forwards_timeout_and_server_health_lifecycle(tmp_path, capsys, monkeypatch):
    health_path = tmp_path / ".server_health.json"
    # Corrupt entries must normalize cleanly instead of crashing.
    health_path.write_text(
        json.dumps({"srv1": "corrupt", "srv2": {"consecutive_failures": "bad", "opened_until": "nan"}}),
        encoding="utf-8",
    )
    health = ServerHealthStore(base_dir=tmp_path)
    assert health.is_available("srv1") is True
    assert health.is_available("srv2") is True
    health.record_failure("srv1", "boom")
    assert "srv1" in health.snapshot()
    assert health.remove("srv1") is True
    assert "srv1" not in health.snapshot()

    captured = {}

    class DummySched:
        def __init__(self):
            self.health = health
            self.server_mgr = MagicMock()
            self.server_mgr.list_servers.return_value = {"srv2": {"host": "10.0.0.2"}}

        def active_load(self):
            return {"srv2": 0}

        def run_on_best(self, command, timeout=None):
            captured["best"] = (command, timeout)
            return {"success": True, "server": "srv2", "weight": 90.0, "output": "done", "error": None}

    sched = DummySched()
    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (MagicMock(), sched.server_mgr, MagicMock(), sched) + tuple(MagicMock() for _ in range(7)),
    )
    cloudmesh_main.cmd_run(
        argparse.Namespace(
            command="whoami",
            servers=None,
            best=True,
            timeout=31,
            as_json=False,
            allow_failures=False,
        )
    )
    assert captured["best"] == ("whoami", 31)

    # Unknown server status must report not found and exit 1 rather than claiming healthy.
    with pytest.raises(SystemExit) as exc_info:
        cloudmesh_main.cmd_server_status(argparse.Namespace(name="nonexistent", as_json=False))
    assert exc_info.value.code == 1
    out_unknown = capsys.readouterr().out
    assert "not found" in out_unknown.lower()

    # Configured healthy server without prior failures still appears in fleet status table.
    cloudmesh_main.cmd_server_status(argparse.Namespace(name=None, as_json=False))
    out_table = capsys.readouterr().out
    assert "srv2" in out_table


def test_package_deployer_and_ssh_util_block_injection():
    mgr = MagicMock()
    mgr.get_server_info.return_value = {"os_type": "openbsd"}
    mgr.execute.return_value = {"success": True, "stdout": "installed"}
    deployer = deploy.PackageDeployer(mgr)
    deployer._detect_package_manager = lambda _n: "pkg_add"

    assert deployer.check_installed("bsd1", "python%3") is True
    for bad_pkg in ("vim; id", "nginx $(whoami)", "pkg with space", "bad'quote", ""):
        with pytest.raises(ValueError):
            deployer.install("bsd1", bad_pkg)
        with pytest.raises(ValueError):
            deployer.check_installed("bsd1", bad_pkg)

    for bad_host in ("-oProxyCommand=sh", "host name", "bad\nhost", ""):
        with pytest.raises(ValueError):
            ssh_util.build_ssh_cmd(bad_host, "root", "")
    for bad_user in ("-oLocalCommand=id", "ro ot", ""):
        with pytest.raises(ValueError):
            ssh_util.build_ssh_cmd("10.0.0.1", bad_user, "")
    with pytest.raises(ValueError):
        ssh_util.build_ssh_cmd("10.0.0.1", "root", "-oProxyCommand=id")


def test_acl_disabled_user_denied_and_corrupt_acl_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(acl, "DATA_DIR", str(tmp_path))
    acl.add_user("alice", "S3cretPass!", role="admin")
    assert acl.check_permission("alice", "run") is True
    acl.disable_user("alice")
    assert acl.check_permission("alice", "run") is False
    acl.enable_user("alice")
    assert acl.check_permission("alice", "run") is True

    # Corrupt acl.json must not raise JSONDecodeError.
    (tmp_path / "acl.json").write_text("{corrupt", encoding="utf-8")
    assert acl.check_permission("alice", "run") is False


def test_releases_https_guard_and_draft_prerelease_lts_filter():
    for bad_url in ("file:///etc/passwd", "http://example.com/release.tar.gz", ""):
        with pytest.raises(releases.ReleaseError):
            releases._http_get(bad_url)

    sample = [
        {"tag_name": "v4.1.9", "draft": True, "prerelease": False},
        {"tag_name": "v4.1.8-rc1", "draft": False, "prerelease": True},
        {"tag_name": "v4.1.3", "draft": False, "prerelease": False},
        {"tag_name": "v4.1.1", "draft": False, "prerelease": False},
    ]
    picked = releases.select_lts_release(sample)
    assert picked["tag_name"] == "v4.1.3"


def test_ddos_depth_limit_and_slowloris_incomplete_header():
    deep = {"action": "ping", "a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}
    ok, reason = PacketValidator.validate(json.dumps(deep).encode("utf-8"))
    assert ok is False
    assert "deep" in reason.lower()

    shallow = {"action": "ping", "a": {"b": 1}}
    ok2, parsed = PacketValidator.validate(json.dumps(shallow).encode("utf-8"))
    assert ok2 is True
    assert parsed["action"] == "ping"

    sock = MagicMock()
    sock.recv.return_value = b"\x00\x01"
    guard = SlowlorisGuard(read_timeout=1)
    valid, msg = guard.check(sock)
    assert valid is False
    assert "incomplete" in msg.lower()


def test_webhooks_encoding_permissions_and_plugins_behavior(tmp_path, monkeypatch):
    monkeypatch.setattr(webhooks, "DATA_DIR", str(tmp_path / "wh"))
    webhooks.add_webhook(
        "tg",
        "https://api.telegram.org/bot123:ABC",
        webhook_type="telegram",
        chat_id="999",
    )
    wh_file = tmp_path / "wh" / "webhooks.json"
    if os.name != "nt":
        assert stat.S_IMODE(wh_file.stat().st_mode) == 0o600

    sent_cmds = []
    real_run = subprocess.run

    def fake_curl_only(cmd, **kw):
        if isinstance(cmd, list) and cmd and cmd[0] == "curl":
            sent_cmds.append(cmd)
            return argparse.Namespace(returncode=0, stdout="", stderr="")
        return real_run(cmd, **kw)

    monkeypatch.setattr(webhooks.subprocess, "run", fake_curl_only)
    webhooks.send_webhook("CPU > 90% & disk+ram critical", event_type="alert")
    assert sent_cmds
    form_arg = sent_cmds[0][sent_cmds[0].index("-d") + 1]
    assert "%26" in form_arg and "%25" in form_arg
    assert webhooks.webhook_log(0) == []

    # Plugins: local stderr fallback + unknown server error + custom DATA_DIR
    pdir = tmp_path / "ws" / "data"
    monkeypatch.setattr(plugins, "DATA_DIR", str(pdir))
    plugins.add_plugin(
        "errplug",
        f'"{sys.executable}" -c "import sys; sys.stderr.write(\'warn-msg\')"',
        targets="local",
    )
    with pytest.warns(UserWarning):
        out = plugins.run_plugin("errplug")
    assert "warn-msg" in out

    plugins.add_plugin("remplug", "uptime", targets="all")
    assert "not found" in plugins.run_plugin("remplug", server_name="missing-box")


def test_docker_exec_custom_cmd_and_logagg_follow_and_stats(tmp_path, monkeypatch):
    monkeypatch.setattr(docker, "_get_server", lambda _n: {"host": "10.0.0.5", "user": "root", "key": ""})
    seen = []
    monkeypatch.setattr(docker, "_run_ssh", lambda h, u, k, c: seen.append(c) or ("uid=0", 0))
    assert docker.docker_action("srv1", "exec", "web", cmd="id -u") == "uid=0"
    assert seen[-1].endswith("id -u")

    # follow_log uses tail -n 50 and stops immediately on EOF
    monkeypatch.setattr(logagg, "_get_server", lambda _n: {"host": "10.0.0.5", "user": "root", "key": ""})
    popen_cmds = []

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            popen_cmds.append(cmd)
            self._lines = iter(["line-1\n", "line-2\n", ""])
            self.stdout = self

        def readline(self):
            return next(self._lines, "")

        def terminate(self):
            pass

    monkeypatch.setattr(logagg.subprocess, "Popen", FakePopen)
    assert logagg.follow_log("srv1", "/var/log/messages") == "line-1\nline-2"
    assert any("tail -n 50" in part for part in popen_cmds[0])

    # LogAggregator.stats aggregates "all" sources instead of counting error string as 1 line
    monkeypatch.setattr(logagg, "DATA_DIR", str(tmp_path / "logs"))
    agg = logagg.LogAggregator()
    agg.add_source(server="all", path="/var/log/syslog", tag="syslog")
    monkeypatch.setattr(
        logagg,
        "aggregate_logs",
        lambda paths, lines=200: [{"server": "s1", "entries": ["a", "b"]}, {"server": "s2", "entries": ["c"]}],
    )
    stats_out = agg.stats()
    assert "syslog: 3 line(s)" in stats_out
    assert "total: 3 line(s)" in stats_out


def test_pid_permission_error_zero_limits_dashboard_and_tui(tmp_path, monkeypatch, capsys):
    svc = ServiceMode(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    svc.pid_file = tmp_path / "service.pid"
    svc.log_file = tmp_path / "service.log"
    svc.pid_file.write_text("7777\n", encoding="utf-8")
    monkeypatch.setattr(
        os,
        "kill",
        lambda _pid, _sig: (_ for _ in ()).throw(PermissionError("eperm")),
    )
    assert svc.status() is True
    assert svc.pid_file.exists()

    monkeypatch.setattr(reshistory, "DATA_DIR", str(tmp_path / "rh"))
    os.makedirs(reshistory.DATA_DIR, exist_ok=True)
    rh_pid = Path(reshistory.DATA_DIR) / ".reshistory_auto.pid"
    rh_pid.write_text("8888", encoding="utf-8")
    st = reshistory.auto_status()
    assert st == {"running": True, "pid": 8888}
    assert rh_pid.exists()

    # Zero/negative limit guards
    (tmp_path / "history").mkdir(parents=True, exist_ok=True)
    hm = HistoryManager(MagicMock(), base_dir=tmp_path)
    hm.record_snapshot("srv1", {"cpu_percent": 12.0})
    assert hm.get_history("srv1", limit=0) == []

    cl = CommandLog(base_dir=tmp_path)
    cl.log("run", "uptime")
    assert cl.get_recent(0) == []

    (Path(reshistory.DATA_DIR) / "resource_history.json").write_text(
        json.dumps({"srv1": [{"cpu": 10}]}), encoding="utf-8"
    )
    assert reshistory.show_history("srv1", limit=0) == []

    monkeypatch.setattr(watcher, "DATA_DIR", str(tmp_path / "wt"))
    os.makedirs(watcher.DATA_DIR, exist_ok=True)
    (Path(watcher.DATA_DIR) / "watchers.json").write_text(
        json.dumps({"watchers": [], "alerts": [{"msg": "x"}]}), encoding="utf-8"
    )
    assert watcher.watcher_alerts(0) == []

    # Dashboard bar clamping
    assert "█" * 20 in dashboard._usage_bar(250)
    assert "░" * 20 in dashboard._usage_bar(-20)

    # TUI empty plan does not hang
    empty_sched = MagicMock()
    empty_sched.get_distribution_plan.return_value = {}
    tui = InteractiveTUI(MagicMock(), MagicMock(), empty_sched, MagicMock(), MagicMock())
    monkeypatch.setattr("cloudmesh.core.tui.Prompt.ask", lambda *a, **kw: "2")
    tui._plan()
    assert "No devices configured" in capsys.readouterr().out


def test_cmd_config_export_import_logagg_health_drain_and_server_remove(tmp_path, monkeypatch):
    base = tmp_path / "base"
    data = base / "data"
    data.mkdir(parents=True)
    (data / "logagg_sources.json").write_text('[{"tag": "app", "path": "/var/log/app.log"}]', encoding="utf-8")
    (base / ".server_health.json").write_text('{"srv1": {"consecutive_failures": 1}}', encoding="utf-8")
    (base / ".node_drain.json").write_text('{"n1": {"reason": "upgrade"}}', encoding="utf-8")

    monkeypatch.setenv("CLOUDMESH_DIR", str(base))

    # Export preserves logagg_sources.json, .server_health.json, and .node_drain.json with 0o600 on private files
    sec_out = tmp_path / "sec_export"
    cloudmesh_main.cmd_config(argparse.Namespace(action="export", output=str(sec_out)))
    assert (sec_out / "logagg_sources.json").is_file()
    assert (sec_out / ".server_health.json").is_file()
    assert (sec_out / ".node_drain.json").is_file()
    if os.name != "nt":
        assert stat.S_IMODE((sec_out / ".server_health.json").stat().st_mode) == 0o600
        assert stat.S_IMODE((sec_out / ".node_drain.json").stat().st_mode) == 0o600

    dest_base = tmp_path / "dest_base"
    dest_data = dest_base / "data"
    dest_base.mkdir(parents=True)
    monkeypatch.setenv("CLOUDMESH_DIR", str(dest_base))
    cloudmesh_main.cmd_config(argparse.Namespace(action="import", source=str(sec_out)))
    assert (dest_data / "logagg_sources.json").is_file()
    assert (dest_base / ".server_health.json").is_file()
    assert (dest_base / ".node_drain.json").is_file()

    # cmd_server_remove purges stale health record
    health = ServerHealthStore(base_dir=dest_base)
    assert "srv1" in health.snapshot()
    srv_mgr = MagicMock()
    srv_mgr.remove_server.return_value = True
    sched = MagicMock()
    sched.health = health
    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (None, srv_mgr, None, sched) + (None,) * 7,
    )
    cloudmesh_main.cmd_server_remove(argparse.Namespace(name="srv1"))
    assert "srv1" not in health.snapshot()

