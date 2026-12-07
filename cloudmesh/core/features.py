import os
import json
import shlex
import subprocess
import time
from pathlib import Path
from datetime import datetime

from cloudmesh.core.osprofile import get_profile
from cloudmesh.core.paths import state_file


def ping_all(server_mgr, node_keys=None):
    results = {}
    for name in server_mgr.list_servers():
        try:
            ok, msg = server_mgr.test_connection(name)
            results[name] = {"type": "server", "online": ok, "msg": msg}
        except Exception as e:
            results[name] = {"type": "server", "online": False, "msg": str(e)}
    if node_keys:
        from cloudmesh.core.node_client import NodeClient
        for name, info in node_keys.items():
            try:
                c = NodeClient.from_config(info, name=name)
                online = c.ping()
                results[name] = {"type": "node", "online": online, "msg": "OK" if online else "OFFLINE"}
            except Exception as e:
                results[name] = {"type": "node", "online": False, "msg": str(e)}
    return results


def _profile_for(server_mgr, name):
    try:
        info = server_mgr.get_server_info(name) or {}
    except Exception:
        info = {}
    return get_profile(info.get("os_type"))


def get_uptime(server_mgr, name):
    try:
        profile = _profile_for(server_mgr, name)
        r = server_mgr.execute(name, profile.uptime_cmd())
        return r["stdout"] if r["exit_code"] == 0 else "N/A"
    except Exception:
        return "N/A"


def get_top_processes(server_mgr, name, limit=5, sort_by="cpu"):
    try:
        profile = _profile_for(server_mgr, name)
        r = server_mgr.execute(name, profile.top_cmd(sort_by, limit))
        if r["exit_code"] != 0:
            return []
        return profile.parse_top(r["stdout"], sort_by, limit)
    except Exception:
        return []


def get_disk_detail(server_mgr, name):
    try:
        profile = _profile_for(server_mgr, name)
        r = server_mgr.execute(name, profile.disk_detail_cmd())
        if r["exit_code"] != 0:
            return []
        return profile.parse_disk_detail(r["stdout"])
    except Exception:
        return []


def get_network_info(server_mgr, name):
    try:
        profile = _profile_for(server_mgr, name)
        r = server_mgr.execute(name, profile.network_cmd())
        return r["stdout"] if r["exit_code"] == 0 else "N/A"
    except Exception:
        return "N/A"


def get_logged_users(server_mgr, name):
    try:
        profile = _profile_for(server_mgr, name)
        r = server_mgr.execute(name, profile.who_cmd())
        return r["stdout"] if r["exit_code"] == 0 else "N/A"
    except Exception:
        return "N/A"


def search_files(server_mgr, name, path, pattern):
    path_str = str(path or ".").strip() or "."
    if path_str.startswith("-"):
        path_str = f"./{path_str}"
    cmd = (
        f"find {shlex.quote(path_str)} -name {shlex.quote(str(pattern))} "
        "-type f 2>/dev/null | head -n 20"
    )
    try:
        r = server_mgr.execute(name, cmd)
        if r["exit_code"] != 0:
            return []
        return [line for line in r["stdout"].splitlines() if line.strip()]
    except Exception:
        return []


def get_recent_logs(server_mgr, name, log_file=None, lines=20):
    safe_lines = max(1, int(lines))
    paths = (log_file,) if log_file else _profile_for(server_mgr, name).log_paths()
    cmd = " || ".join(f"tail -n {safe_lines} {shlex.quote(path)} 2>/dev/null" for path in paths)
    try:
        r = server_mgr.execute(name, cmd)
        return r["stdout"] if r["exit_code"] == 0 else "N/A"
    except Exception:
        return "N/A"


def snapshot_full_config(security, storage=None):
    """Build a complete configuration snapshot combining ``config.json`` and SQLite.

    Version 5 stores servers (and authoritative groups) in SQLite rather than
    ``config.json``. Including them in exported snapshots and saved profiles
    makes round-trip backup/profile workflows lossless while keeping the live
    ``config.json`` free of ``"servers"``.
    """
    config = dict(security.load_config())
    legacy_servers = config.get("servers")
    merged_servers = dict(legacy_servers) if isinstance(legacy_servers, dict) else {}
    if storage is None and getattr(security, "base_dir", None) is not None:
        try:
            from .storage import StorageManager

            storage = StorageManager(security.base_dir)
        except Exception:
            storage = None
    if storage is not None:
        try:
            for row in storage.list_servers():
                name = row.get("name")
                if not name:
                    continue
                entry = {
                    "host": row.get("host", ""),
                    "user": row.get("user", "root"),
                    "port": row.get("port", 22),
                }
                if row.get("key_path"):
                    entry["key_path"] = row["key_path"]
                if row.get("password"):
                    entry["password"] = row["password"]
                if row.get("os_type"):
                    entry["os_type"] = row["os_type"]
                if row.get("status"):
                    entry["status"] = row["status"]
                merged_servers[name] = entry
        except Exception:
            pass
        try:
            db_groups = storage.list_groups()
            if db_groups or "groups" not in config:
                config["groups"] = db_groups
        except Exception:
            pass
    config["servers"] = merged_servers
    return config


def restore_full_config(security, data, storage=None):
    """Restore a snapshot produced by :func:`snapshot_full_config` or legacy 4.x.

    Servers and groups are written to SQLite, and ``"servers"`` is stripped
    before writing ``config.json`` so the v5 SQLite-only registry invariant
    checked by ``cm doctor`` remains intact.
    """
    if not isinstance(data, dict):
        raise ValueError("Configuration snapshot must be a JSON object")
    clean = dict(data)
    servers = clean.pop("servers", None)
    groups = clean.get("groups")

    if storage is None and getattr(security, "base_dir", None) is not None:
        try:
            from .storage import StorageManager

            storage = StorageManager(security.base_dir)
        except Exception:
            storage = None

    security.save_config(clean)

    if storage is not None and isinstance(servers, dict):
        existing = {row["name"] for row in storage.list_servers() if row.get("name")}
        for stale in existing - set(servers.keys()):
            storage.remove_server(stale)
        for name, info in servers.items():
            if not isinstance(info, dict):
                continue
            if name in existing:
                storage.remove_server(name)
            storage.add_server(
                name=name,
                host=str(info.get("host", "")),
                user=str(info.get("user", "root")),
                port=int(info.get("port", 22) or 22),
                key_path=info.get("key_path") or info.get("key") or None,
                password=info.get("password") or None,
            )
            if info.get("os_type"):
                storage.update_server_os_type(name, str(info["os_type"]))
            if info.get("status"):
                storage.update_server_status(name, str(info["status"]))
        storage.mark_legacy_imported("servers")

    if storage is not None and isinstance(groups, dict):
        existing_groups = set(storage.list_groups().keys())
        for stale_group in existing_groups - set(groups.keys()):
            storage.delete_group(stale_group)
        for group_name, members in groups.items():
            if group_name in existing_groups:
                storage.delete_group(group_name)
            storage.create_group(group_name)
            if isinstance(members, list):
                for member in members:
                    storage.add_to_group(group_name, str(member), "server")
        storage.mark_legacy_imported("groups")
    return True


def export_config(security, filepath):
    config = snapshot_full_config(security)
    out = Path(filepath)
    out.write_text(json.dumps(config, indent=2), encoding="utf-8")
    if os.name != "nt":
        try:
            out.chmod(0o600)
        except OSError:
            pass
    return True


def import_config(security, filepath):
    data = json.loads(Path(filepath).read_text(encoding="utf-8"))
    return restore_full_config(security, data)


def encrypt_file(filepath, key=None):
    from cryptography.fernet import Fernet
    if key is None:
        key = Fernet.generate_key()
    f = Fernet(key)
    data = Path(filepath).read_bytes()
    encrypted = f.encrypt(data)
    out = Path(f"{filepath}.encrypted")
    out.write_bytes(encrypted)
    return key, str(out)


def decrypt_file(filepath, key):
    from cryptography.fernet import Fernet
    f = Fernet(key)
    src = str(filepath)
    data = Path(src).read_bytes()
    decrypted = f.decrypt(data)
    if src.endswith(".encrypted") and len(src) > len(".encrypted"):
        out = Path(src[: -len(".encrypted")])
    else:
        out = Path(f"{src}.decrypted")
    out.write_bytes(decrypted)
    return str(out)


def network_speed_test(server_mgr, name, target="8.8.8.8", count=3):
    target_str = str(target or "").strip()
    if not target_str or target_str.startswith("-") or any(ch.isspace() for ch in target_str):
        return "N/A"
    try:
        safe_count = max(1, int(count))
    except (TypeError, ValueError):
        return "N/A"
    cmd = f"ping -c {safe_count} {shlex.quote(target_str)} 2>/dev/null"
    try:
        r = server_mgr.execute(name, cmd)
        if r["exit_code"] == 0:
            for line in r["stdout"].split("\n"):
                if "avg" in line or "mdev" in line:
                    return line.strip()
        return "N/A"
    except Exception:
        return "N/A"


def scan_subnet(subnet, port=9999, timeout=1):
    import socket
    found = []
    base = ".".join(subnet.split(".")[:3])
    for i in range(1, 255):
        ip = f"{base}.{i}"
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            result = s.connect_ex((ip, port))
            if result == 0:
                found.append(ip)
            s.close()
        except Exception:
            pass
    return found


def cleanup_old(security, jobs_dir=None, max_age_days=7):
    removed = 0
    backups = security.list_backups()
    cutoff = time.time() - (max_age_days * 86400)
    for b in backups:
        try:
            if b.stat().st_mtime < cutoff:
                b.unlink()
                removed += 1
        except Exception:
            pass
    if jobs_dir:
        jd = Path(jobs_dir)
        if jd.exists():
            for f in jd.glob("*.json"):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                        removed += 1
                except Exception:
                    pass
    return removed


def generate_report(server_mgr, monitor, node_keys=None):
    report = {"timestamp": datetime.now().isoformat(), "servers": {}, "nodes": {}}
    for name in server_mgr.list_servers():
        try:
            m = monitor.get_all_metrics(name)
            report["servers"][name] = m
        except Exception:
            report["servers"][name] = None
    if node_keys:
        from cloudmesh.core.node_client import NodeClient
        for name, info in node_keys.items():
            try:
                c = NodeClient.from_config(info, name=name)
                m = c.get_metrics()
                report["nodes"][name] = m
            except Exception:
                report["nodes"][name] = None
    return report


def _read_alias_mirror(f):
    """Read a name-to-command map, accepting strings or command dictionaries.

    Missing, unreadable, invalid, or non-object JSON yields an empty map.
    """
    aliases = {}
    if f.exists():
        try:
            data = json.loads(f.read_text())
            if isinstance(data, dict):
                for name, command in data.items():
                    if isinstance(command, dict):
                        command = command.get("command", "")
                    aliases[name] = str(command)
        except Exception:
            pass
    return aliases


def create_alias(name, command, aliases_file=None, storage=None):
    """Create or replace an alias and return True on completion.

    command may be a value converted to text or a dictionary containing
    command. With storage, attempt a marker-guarded JSON import and mirror
    the updated database; storage failures fall back to writing JSON alone.
    Mirror write errors are suppressed on the storage path, but file write
    errors from the JSON-only path propagate.
    """
    f = Path(aliases_file) if aliases_file else state_file(".aliases.json")
    if isinstance(command, dict):
        command = command.get("command", "")
    command = str(command)
    if storage is not None:
        try:
            imported_clean = storage.legacy_imported("aliases")
            if not imported_clean:
                ok = True
                for aname, acmd in _read_alias_mirror(f).items():
                    try:
                        storage.upsert_alias(aname, acmd)
                    except Exception:
                        ok = False
                        continue
                if ok:
                    storage.mark_legacy_imported("aliases")
                    imported_clean = True
            storage.upsert_alias(name, command)
            if imported_clean:
                _push_alias_mirror(storage, f)
            else:
                # Import incomplete: merge only the new key so unimported
                # legacy rows in the JSON source are never clobbered.
                mirror = _read_alias_mirror(f)
                mirror[name] = command
                f.write_text(json.dumps(mirror, indent=2))
            return True
        except Exception:
            pass
    aliases = _read_alias_mirror(f)
    aliases[name] = command
    f.write_text(json.dumps(aliases, indent=2))
    return True


def _push_alias_mirror(storage, f):
    """Rewrite changed alias JSON from storage, suppressing read/write errors."""
    try:
        rows = storage.list_aliases()
    except Exception:
        return
    if rows != _read_alias_mirror(f):
        try:
            f.write_text(json.dumps(rows, indent=2))
        except Exception:
            pass


def get_aliases(aliases_file=None, storage=None):
    """Return aliases from storage, falling back to JSON when empty or failing.

    Supplying storage also attempts a marker-guarded legacy import.
    Missing or unreadable JSON yields an empty dictionary.
    """
    f = Path(aliases_file) if aliases_file else state_file(".aliases.json")
    if storage is not None:
        try:
            if not storage.legacy_imported("aliases"):
                ok = True
                for aname, acmd in _read_alias_mirror(f).items():
                    try:
                        storage.upsert_alias(aname, acmd)
                    except Exception:
                        ok = False
                        continue
                if ok:
                    storage.mark_legacy_imported("aliases")
            rows = storage.list_aliases()
            return rows
        except Exception:
            pass
    return _read_alias_mirror(f)


def remove_alias(name, aliases_file=None, storage=None):
    """Remove an alias and return whether it was found before deletion.

    With storage, suppress database and mirror errors; True does not confirm
    a successful deletion. Without storage, JSON file write errors propagate.
    """
    f = Path(aliases_file) if aliases_file else state_file(".aliases.json")
    if storage is not None:
        try:
            existed = name in storage.list_aliases()
        except Exception:
            existed = False
        try:
            storage.remove_alias(name)
        except Exception:
            pass
        _push_alias_mirror(storage, f)
        return existed
    aliases = get_aliases(aliases_file)
    if name in aliases:
        del aliases[name]
        f.write_text(json.dumps(aliases, indent=2))
        return True
    return False


def get_version():
    """Return package version, Python version, and platform information.

    The version comes from the *installed* package metadata, not from
    `pyproject.toml`, so bumping the declared version does not change what
    `cm --version` prints until the package is reinstalled. The fallback below
    is what a source checkout with no installed distribution reports, and it has
    to be kept in step with `pyproject.toml` by hand -- which is exactly why
    `test_release_metadata.py` pins the two against each other.

    The fallback lives in `cloudmesh._version`, which the agent and the relay
    can import without pulling in this module. The returned dictionary has
    `version`, `python` (major.minor.micro), and `platform` (sys.platform).
    """
    try:
        from cloudmesh._version import resolve_version

        ver = resolve_version()
    except Exception:  # source checkout imported as a bare directory
        try:
            from _version import __version__ as ver
        except Exception:
            ver = "5.2.0"
    return {
        "version": ver,
        "python": f"{__import__('sys').version_info.major}.{__import__('sys').version_info.minor}.{__import__('sys').version_info.micro}",
        "platform": __import__('sys').platform,
    }
