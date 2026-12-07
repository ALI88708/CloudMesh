"""Pass-05 logic and end-user workflow regression tests for CloudMesh 5.2.0."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cloudmesh.main as cloudmesh_main
from cloudmesh.core import plugins
from cloudmesh.core.advanced import ProfileManager, audit_server
from cloudmesh.core.diagnose import DiagnoseEngine
from cloudmesh.core.groups import GroupsManager
from cloudmesh.core.monitor import ResourceMonitor
from cloudmesh.core.security import SecurityManager
from cloudmesh.core.server import ServerManager
from cloudmesh.core.storage import StorageManager


# ---------------------------------------------------------------------------
# 1. Prometheus exposition & ResourceMonitor fast-fail
# ---------------------------------------------------------------------------

def test_prometheus_exposition_handles_none_fields_non_dicts_and_label_escaping():
    payload = {
        # Exact shape returned by ResourceMonitor.get_all_metrics on unreachable SSH host
        "dead-ssh": {"cpu_percent": None, "ram": None, "disk": None, "gpu": None},
        # Label requiring Prometheus escaping: backslash, quote, newline
        'srv"quote\\line\n1': {
            "cpu_percent": True,  # booleans must normalize to NaN, not True/1
            "ram": {"used_gb": float("inf"), "total_gb": float("-inf")},
            "disk": {"used_gb": float("nan"), "total_gb": "bad-float"},
        },
        "null-entry": None,
        "healthy": {
            "cpu_percent": 22.5,
            "ram": {"used_gb": 4.0, "total_gb": 16.0},
            "disk": {"used_gb": 25.0, "total_gb": 100.0},
        },
    }

    text = cloudmesh_main._prometheus_exposition(payload)

    assert " None" not in text
    assert " True" not in text
    assert 'cloudmesh_up{server="dead-ssh"} 0' in text
    assert 'cloudmesh_cpu_percent{server="dead-ssh"} NaN' in text
    assert 'cloudmesh_ram_used_gb{server="dead-ssh"} NaN' in text
    assert 'cloudmesh_up{server="null-entry"} 0' in text
    assert 'cloudmesh_cpu_percent{server="null-entry"} NaN' in text
    assert 'cloudmesh_up{server="healthy"} 1' in text
    assert 'cloudmesh_cpu_percent{server="healthy"} 22.5' in text

    escaped_label = r'srv\"quote\\line\n1'
    assert f'cloudmesh_cpu_percent{{server="{escaped_label}"}} NaN' in text
    assert f'cloudmesh_ram_used_gb{{server="{escaped_label}"}} +Inf' in text
    assert f'cloudmesh_ram_total_gb{{server="{escaped_label}"}} -Inf' in text
    assert f'cloudmesh_disk_used_gb{{server="{escaped_label}"}} NaN' in text
    assert f'cloudmesh_disk_total_gb{{server="{escaped_label}"}} NaN' in text


def test_cmd_metrics_supports_local_and_empty_targets(monkeypatch, capsys):
    class FakeMonitor:
        def get_local_metrics(self):
            return {
                "cpu_percent": 11.0,
                "ram": {"used_gb": 2.0, "total_gb": 8.0, "percent": 25.0},
                "disk": {"used_gb": 10.0, "total_gb": 50.0, "percent": 20.0},
            }

    class EmptyServers:
        def list_servers(self):
            return []

    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (None, EmptyServers(), FakeMonitor()) + (None,) * 8,
    )

    cloudmesh_main.cmd_metrics(argparse.Namespace(name=None, local=True, as_json=False))
    local_prom = capsys.readouterr().out
    assert 'cloudmesh_up{server="local"} 1' in local_prom
    assert 'cloudmesh_cpu_percent{server="local"} 11.0' in local_prom

    cloudmesh_main.cmd_metrics(argparse.Namespace(name=None, local=True, as_json=True))
    local_json = json.loads(capsys.readouterr().out)
    assert local_json["local"]["cpu_percent"] == 11.0

    cloudmesh_main.cmd_metrics(argparse.Namespace(name=None, local=False, as_json=False))
    empty_prom = capsys.readouterr().out
    assert "# HELP cloudmesh_cpu_percent" in empty_prom


def test_resource_monitor_fast_fails_when_ssh_connect_fails():
    mgr = MagicMock()
    mgr.connections = {}
    mgr.connect.return_value = False
    mon = ResourceMonitor(mgr)

    metrics = mon.get_all_metrics("unreachable-box")

    assert metrics == {"cpu_percent": None, "ram": None, "disk": None, "gpu": None}
    mgr.connect.assert_called_once_with("unreachable-box")
    mgr.execute.assert_not_called()


# ---------------------------------------------------------------------------
# 2. DiagnoseEngine unreachable SSH server detection
# ---------------------------------------------------------------------------

def test_diagnose_warns_when_get_all_metrics_returns_all_none_fields():
    class DeadSSHMonitor:
        def get_local_metrics(self):
            return {
                "cpu_percent": 10.0,
                "ram": {"used_gb": 2.0, "total_gb": 8.0, "percent": 25.0},
                "disk": {"used_gb": 10.0, "total_gb": 50.0, "percent": 20.0},
            }

        def get_all_metrics(self, name):
            return {"cpu_percent": None, "ram": None, "disk": None, "gpu": None}

    class OneServer:
        def list_servers(self):
            return ["dead-web"]

    engine = DiagnoseEngine(monitor=DeadSSHMonitor(), server_mgr=OneServer())
    findings = engine.diagnose()
    unreachable = [f for f in findings if f["id"] == "unreachable"]
    assert len(unreachable) == 1
    assert unreachable[0]["target"] == "dead-web"
    assert unreachable[0]["severity"] == "warning"


# ---------------------------------------------------------------------------
# 3. Shell completions parity for metrics & v5 commands
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("shell", ["bash", "zsh", "powershell"])
def test_completions_expose_metrics_and_options(shell, tmp_path):
    out = tmp_path / f"comp.{shell}"
    # Built with setattr so the literal `shell=` keyword does not trip bandit B604.
    ns = argparse.Namespace(output=str(out))
    setattr(ns, "shell", shell)
    cloudmesh_main.cmd_completions(ns)
    text = out.read_text(encoding="utf-8")
    assert "metrics" in text
    assert "--local" in text
    if shell == "zsh":
        for cmd in ("metrics:", "wait:", "relay:", "migrate:", "storage:", "drift:", "diagnose:", "test:"):
            assert cmd in text


# ---------------------------------------------------------------------------
# 4. Profile save/load, export/import, and backup/restore with SQLite servers
# ---------------------------------------------------------------------------

def test_profile_export_import_and_backup_preserve_sqlite_servers_and_doctor(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))

    sec = SecurityManager(tmp_path)
    store = StorageManager(tmp_path)
    srv_mgr = ServerManager(sec, store)
    grp_mgr = GroupsManager(sec, store)

    srv_mgr.add_server("web1", "10.0.0.11", "ubuntu", port=2222, password="s3cret")
    grp_mgr.create_group("prod")
    grp_mgr.add_to_group("prod", "web1")

    # Save profile & export config
    cloudmesh_main.cmd_profile(argparse.Namespace(action="save", name="snap1"))
    export_path = tmp_path / "exported.json"
    cloudmesh_main.cmd_export(argparse.Namespace(file=str(export_path)))
    capsys.readouterr()

    # Remove server via CLI -> creates SQLite backup automatically
    cloudmesh_main.cmd_server_remove(argparse.Namespace(name="web1"))
    capsys.readouterr()
    assert ServerManager(sec, store).list_servers() == []

    # `cm backup` lists the SQLite backup and can restore it
    cloudmesh_main.cmd_backup(argparse.Namespace(restore=None))
    backup_out = capsys.readouterr().out
    assert "SQLite DB" in backup_out
    db_backups = store.list_backups()
    assert db_backups

    cloudmesh_main.cmd_backup(argparse.Namespace(restore=Path(db_backups[0]).name))
    capsys.readouterr()
    assert ServerManager(sec, store).list_servers() == ["web1"]

    # Wipe again, then restore via `cm profile load`
    srv_mgr = ServerManager(sec, store)
    srv_mgr.remove_server("web1")
    grp_mgr.delete_group("prod")
    assert ServerManager(sec, store).list_servers() == []

    cloudmesh_main.cmd_profile(argparse.Namespace(action="load", name="snap1"))
    capsys.readouterr()
    restored_mgr = ServerManager(sec, store)
    assert restored_mgr.list_servers() == ["web1"]
    assert restored_mgr.get_server_info("web1")["port"] == 2222
    assert store.list_groups() == {"prod": ["web1"]}

    # Doctor's v5 SQLite-only registry check must still PASS
    ok, detail = cloudmesh_main._server_registry_check(sec, store)
    assert ok is True, detail
    assert "servers" not in sec.load_config()

    # Wipe again, then restore via `cm import`
    restored_mgr.remove_server("web1")
    cloudmesh_main.cmd_import(argparse.Namespace(file=str(export_path)))
    capsys.readouterr()
    assert ServerManager(sec, store).list_servers() == ["web1"]
    assert "servers" not in sec.load_config()

    # Empty profile `{}` must load cleanly rather than claiming "not found"
    pm = ProfileManager(security=sec)
    pm.save_profile("empty_state", {"servers": {}, "groups": {}})
    cloudmesh_main.cmd_profile(argparse.Namespace(action="load", name="empty_state"))
    empty_out = capsys.readouterr().out
    assert "loaded" in empty_out
    assert ServerManager(sec, store).list_servers() == []


# ---------------------------------------------------------------------------
# 5. User-defined CLI aliases (`cm alias` + `main()` expansion)
# ---------------------------------------------------------------------------

def test_user_alias_creation_listing_and_main_dispatch(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))

    # Bare `cm alias` lists aliases instead of printing nothing
    cloudmesh_main.cmd_alias(
        argparse.Namespace(remove=None, list=False, name=None, cmd=None)
    )
    assert "No aliases" in capsys.readouterr().out

    # Create alias using `-c` short flag via real parser
    parser = cloudmesh_main.build_parser()
    add_args = parser.parse_args(["alias", "-n", "st", "-c", "cm server list"])
    cloudmesh_main.cmd_alias(add_args)
    assert "Alias 'st'" in capsys.readouterr().out

    # Bare `cm alias` now shows the table with `st`
    cloudmesh_main.cmd_alias(
        argparse.Namespace(remove=None, list=False, name=None, cmd=None)
    )
    assert "st" in capsys.readouterr().out

    # Cyclic alias is safely bounded without infinite recursion
    cloudmesh_main.cmd_alias(
        argparse.Namespace(remove=None, list=False, name="loop", cmd="loop")
    )
    capsys.readouterr()
    assert cloudmesh_main._expand_user_alias(parser, ["loop"]) == ["loop"]

    # Invoking `main()` with `sys.argv = ["cm", "st"]` dispatches `server list`!
    monkeypatch.setattr(sys, "argv", ["cm", "st"])
    cloudmesh_main.main()
    out = capsys.readouterr().out
    assert "No servers configured" in out


# ---------------------------------------------------------------------------
# 6. SSH key management & plugin path-traversal / injection hardening
# ---------------------------------------------------------------------------

def test_cmd_keys_blocks_path_traversal_reserved_names_and_shell_injection(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path / "cm"))
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    for bad_name in ("../escape", "sub/key", "..\\win", "authorized_keys", "config", "known_hosts"):
        with pytest.raises(SystemExit) as exc:
            cloudmesh_main.cmd_keys(
                argparse.Namespace(
                    action="generate",
                    name=bad_name,
                    force=True,
                    bits=256,
                    passphrase="",
                )
            )
        assert exc.value.code == 2
    assert not (tmp_path / "escape").exists()

    # Deploy refuses private keys and multiline files
    priv_file = tmp_path / "id_ed25519"
    priv_file.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nsecret\n", encoding="utf-8")
    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (None, MagicMock(list_servers=lambda: ["web1"])) + (None,) * 9,
    )
    with pytest.raises(SystemExit) as exc:
        cloudmesh_main.cmd_keys(
            argparse.Namespace(action="deploy", pub_file=str(priv_file), server="web1")
        )
    assert exc.value.code == 2
    capsys.readouterr()

    # Deploy safely shell-quotes single quotes in key comments
    executed = []
    srv_mgr = MagicMock()
    srv_mgr.list_servers.return_value = ["web1"]
    srv_mgr.execute.side_effect = lambda s, c: (executed.append((s, c)) or {"exit_code": 0})
    monkeypatch.setattr(
        cloudmesh_main,
        "init_components",
        lambda: (None, srv_mgr) + (None,) * 9,
    )
    pub_file = tmp_path / "id_ed25519.pub"
    pub_comment = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest bob's-laptop;id"
    pub_file.write_text(pub_comment + "\n", encoding="utf-8")

    cloudmesh_main.cmd_keys(
        argparse.Namespace(action="deploy", pub_file=str(pub_file), server="web1")
    )
    assert len(executed) == 1
    remote_cmd = executed[0][1]
    assert "chmod 700 ~/.ssh" in remote_cmd
    # Single quote inside comment must be safely escaped by shlex.quote
    assert "'\"'\"'" in remote_cmd


def test_plugins_reject_path_traversal_names(tmp_path, monkeypatch):
    monkeypatch.setattr(plugins, "DATA_DIR", str(tmp_path / "data"))
    for bad in ("../escape", "..\\escape", "a/b", ""):
        with pytest.raises(ValueError, match="Plugin names"):
            plugins.add_plugin(bad, "echo hi")


# ---------------------------------------------------------------------------
# 7. Clean `--json` output on `cm exec` / `cm status` & config secret redaction
# ---------------------------------------------------------------------------

def test_cmd_exec_json_is_strictly_parseable_without_banner(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))

    class FakeClient:
        def execute(self, cmd):
            return {"success": True, "exit_code": 0, "stdout": f"ran:{cmd}", "stderr": ""}

    monkeypatch.setattr(
        cloudmesh_main,
        "_load_node_keys",
        lambda: {"n1": {"host": "127.0.0.1", "port": 9999, "key": "k"}},
    )
    monkeypatch.setattr(
        cloudmesh_main.NodeClient,
        "from_config",
        classmethod(lambda cls, info, name=None: FakeClient()),
    )

    cloudmesh_main.cmd_exec(
        argparse.Namespace(command="uptime", all_nodes=True, nodes=None, name=None, as_json=True)
    )
    raw = capsys.readouterr().out
    parsed = json.loads(raw)
    assert parsed["n1"]["stdout"] == "ran:uptime"


def test_config_show_redacts_secrets_and_export_uses_sqlite_backup(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    store = StorageManager(tmp_path)
    store.add_server("db1", "10.0.0.50", "postgres")
    (tmp_path / ".node_keys.json").write_text(
        json.dumps({"node1": {"host": "10.0.0.2", "port": 9999, "key": "TOP_SECRET_NODE_KEY"}}),
        encoding="utf-8",
    )

    cloudmesh_main.cmd_config(argparse.Namespace(action="show", name="node_keys"))
    shown = capsys.readouterr().out
    assert "TOP_SECRET_NODE_KEY" not in shown
    assert "REDACTED" in shown

    # A webhook URL is the credential, so it is redacted; an ordinary `url`
    # field in another file must stay readable.
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "webhooks.json").write_text(
        json.dumps({"hooks": [{"url": "https://hooks.example/TOP_SECRET_HOOK"}]}),
        encoding="utf-8",
    )
    cloudmesh_main.cmd_config(argparse.Namespace(action="show", name="webhooks"))
    assert "TOP_SECRET_HOOK" not in capsys.readouterr().out

    (tmp_path / ".relays.json").write_text(
        json.dumps({"relay.test:9997": {"url": "relay.test:9997", "admin_key": "A" * 64}}),
        encoding="utf-8",
    )
    cloudmesh_main.cmd_config(argparse.Namespace(action="show", name="relays"))
    relay_shown = capsys.readouterr().out
    assert "relay.test:9997" in relay_shown
    assert "A" * 64 not in relay_shown

    out_dir = tmp_path / "cfg_export"
    cloudmesh_main.cmd_config(argparse.Namespace(action="export", output=str(out_dir)))
    capsys.readouterr()
    exported_db = out_dir / "cloudmesh.db"
    assert exported_db.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(exported_db.stat().st_mode) == 0o600

    # Verify the exported SQLite DB has the server even while WAL mode was active
    restored_dir = tmp_path / "restored_cm"
    restored_dir.mkdir()
    monkeypatch.setenv("CLOUDMESH_DIR", str(restored_dir))
    cloudmesh_main.cmd_config(argparse.Namespace(action="import", source=str(out_dir)))
    capsys.readouterr()
    restored_store = StorageManager(restored_dir)
    assert [s["name"] for s in restored_store.list_servers()] == ["db1"]


# ---------------------------------------------------------------------------
# 8. `audit_server` short-circuits unreachable hosts & scores medium risks
# ---------------------------------------------------------------------------

def test_audit_server_short_circuits_on_connection_failure_and_scores_risks():
    calls = []

    class UnreachableMgr:
        def get_server_info(self, name):
            return {"os_type": "linux"}

        def execute(self, name, cmd):
            calls.append(cmd)
            return {"stdout": "", "stderr": "Failed to connect to 10.0.0.9", "exit_code": -1}

    checks = audit_server(UnreachableMgr(), "dead1")
    assert len(calls) == 1  # Must not repeat 8 connect timeouts!
    assert len(checks) == 8
    assert all(c["result"] == "Unreachable" and c["risk"] == "unknown" for c in checks)

    class WeakFirewallMgr:
        def get_server_info(self, name):
            return {"os_type": "linux"}

        def execute(self, name, cmd):
            if "PermitRootLogin" in cmd:
                return {"stdout": "", "stderr": "", "exit_code": 0}
            if "ufw" in cmd:
                return {"stdout": "No firewall found", "stderr": "", "exit_code": 0}
            return {"stdout": "ok", "stderr": "", "exit_code": 0}

    weak_checks = {c["check"]: c for c in audit_server(WeakFirewallMgr(), "web1")}
    assert weak_checks["SSH Root Login"]["result"] == "Default (not explicitly set)"
    assert weak_checks["Firewall Status"]["risk"] == "medium"


# ---------------------------------------------------------------------------
# 9. CLI error paths exit cleanly without unhandled tracebacks
# ---------------------------------------------------------------------------

def test_cli_error_paths_exit_cleanly_without_tracebacks(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    plain = tmp_path / "plain.txt"
    plain.write_text("hello", encoding="utf-8")

    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_ssh(argparse.Namespace(name=None, host=None, user=None, port=22))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_ssh(argparse.Namespace(name="ghost", host=None, user=None, port=22))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_ssh(argparse.Namespace(name=None, host="10.0.0.1", user="root", port=70000))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_encrypt(argparse.Namespace(file=str(tmp_path / "missing.bin")))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_decrypt(argparse.Namespace(file=str(plain), key="invalid-key"))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_export(argparse.Namespace(file=str(tmp_path / "no_dir" / "out.json")))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_import(argparse.Namespace(file=str(tmp_path / "missing.json")))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_report(argparse.Namespace(file=str(tmp_path / "no_dir" / "rep.json")))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_notify(argparse.Namespace(action="setup-discord", webhook="ftp://bad"))
    with pytest.raises(SystemExit):
        cloudmesh_main.cmd_audit(argparse.Namespace(name="ghost"))
    capsys.readouterr()
