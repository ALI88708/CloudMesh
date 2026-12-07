import json, os, re, subprocess
from cloudmesh.core.ssh_util import run_ssh
from cloudmesh.core.paths import data_dir

_INITIAL_DATA_DIR = str(data_dir())
DATA_DIR = _INITIAL_DATA_DIR
_PLUGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _validate_plugin_name(name):
    if not isinstance(name, str) or not _PLUGIN_NAME.fullmatch(name):
        raise ValueError(
            "Plugin names may contain only letters, digits, '.', '_' and '-'"
        )
    return name


def _data_dir():
    return DATA_DIR if DATA_DIR != _INITIAL_DATA_DIR else str(data_dir())


_PLUGINS_WARNING = (
    "SECURITY WARNING: plugins.json executes arbitrary commands. "
    "NEVER import plugins.json from untrusted sources or sync it "
    "from remote/unknown origins. Only add plugins you personally wrote."
)

def _plugins_dir():
    d = os.path.join(_data_dir(), "plugins")
    os.makedirs(d, exist_ok=True)
    return d

def _plugins_index():
    p = os.path.join(_data_dir(), "plugins.json")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {k: v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
    return {}

def _save_index(idx):
    base = _data_dir()
    os.makedirs(base, exist_ok=True)
    path = os.path.join(base, "plugins.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(idx, f, indent=2)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

def list_plugins():
    idx = _plugins_index()
    plugins = []
    for name, info in idx.items():
        plugins.append({
            "name": name,
            "description": info.get("description", ""),
            "command": info.get("command", ""),
            "targets": info.get("targets", "all")
        })
    return plugins

def add_plugin(name, command, description="", targets="all"):
    _validate_plugin_name(name)
    idx = _plugins_index()
    idx[name] = {
        "command": command,
        "description": description,
        "targets": targets
    }
    _save_index(idx)
    return f"Plugin '{name}' added"

def remove_plugin(name):
    idx = _plugins_index()
    if name in idx:
        del idx[name]
        _save_index(idx)
        return f"Plugin '{name}' removed"
    return f"Plugin '{name}' not found"

def run_plugin(name, server_name=None):
    idx = _plugins_index()
    if name not in idx:
        return f"Plugin '{name}' not found"

    plugin = idx[name]
    cmd = plugin["command"]
    targets = plugin.get("targets", "all")

    if targets == "local":
        import warnings
        warnings.warn(_PLUGINS_WARNING, UserWarning, stacklevel=2)
        try:
            # nosec B602 -- operator-authored local plugin command with explicit warning.
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)  # nosec B602
            return (result.stdout or result.stderr or "").strip()
        except Exception as e:
            return str(e)

    from pathlib import Path
    from cloudmesh.core.security import SecurityManager
    from cloudmesh.core.server import ServerManager
    sec = (
        SecurityManager(base_dir=Path(_data_dir()).parent)
        if DATA_DIR != _INITIAL_DATA_DIR
        else SecurityManager()
    )
    server_mgr = ServerManager(sec)
    known = set(server_mgr.list_servers())
    results = {}

    if server_name:
        if server_name not in known:
            return f"Server '{server_name}' not found"
        try:
            res = server_mgr.execute(server_name, cmd)
            results[server_name] = (res.get("stdout") or res.get("stderr") or "").strip()
        except Exception as exc:
            results[server_name] = str(exc)
    else:
        for sname in server_mgr.list_servers():
            try:
                res = server_mgr.execute(sname, cmd)
                results[sname] = (res.get("stdout") or res.get("stderr") or "").strip()
            except Exception as exc:
                results[sname] = str(exc)

    return results

def _run_remote(srv, cmd):
    host = srv.get("host", "")
    user = srv.get("user", "root")
    key = srv.get("key") or srv.get("key_path") or ""
    out, rc = run_ssh(host, user, key, cmd, timeout=60)
    return out

def import_plugin(filepath):
    if not os.path.exists(filepath):
        return f"File not found: {filepath}"
    try:
        with open(filepath, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return "Import failed: plugin file must contain a JSON object"
        imported = 0
        for name, info in data.items():
            if not isinstance(info, dict):
                continue
            add_plugin(name, info.get("command", ""), info.get("description", ""), info.get("targets", "all"))
            imported += 1
        return f"Imported {imported} plugins"
    except Exception as e:
        return f"Import failed: {e}"

def export_plugin(name, filepath):
    _validate_plugin_name(name)
    idx = _plugins_index()
    if name not in idx:
        return f"Plugin '{name}' not found"
    data = {name: idx[name]}
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return f"Exported to {filepath}"
