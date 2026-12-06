import json, os, shlex, time
from cloudmesh.core.ssh_util import run_ssh
from cloudmesh.core.server_config import get_server as _store_server
from cloudmesh.core.server_config import load_server_config
from cloudmesh.core.paths import data_dir

_INITIAL_DATA_DIR = str(data_dir())
DATA_DIR = _INITIAL_DATA_DIR


def _data_dir():
    return DATA_DIR if DATA_DIR != _INITIAL_DATA_DIR else str(data_dir())


def _load_config():
    return load_server_config()

def _get_server(name):
    return _store_server(name)

def _run_ssh(host, user, key, cmd):
    return run_ssh(host, user, key, cmd)

def _watchers_file():
    return os.path.join(_data_dir(), "watchers.json")

def _load_watchers():
    p = _watchers_file()
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if not isinstance(data.get("watchers"), list):
                    data["watchers"] = []
                if not isinstance(data.get("alerts"), list):
                    data["alerts"] = []
                return data
        except (OSError, ValueError):
            pass
    return {"watchers": [], "alerts": []}

def _save_watchers(data):
    os.makedirs(_data_dir(), exist_ok=True)
    with open(_watchers_file(), "w") as f:
        json.dump(data, f, indent=2)

def add_watcher(name, process_name, server=None, alert_on="stop", threshold=0):
    data = _load_watchers()
    watcher = {
        "name": name,
        "process": process_name,
        "server": server,
        "alert_on": alert_on,
        "threshold": threshold,
        "enabled": True,
        "created": time.strftime("%Y-%m-%d %H:%M:%S")
    }
    data["watchers"].append(watcher)
    _save_watchers(data)
    return f"Watcher '{name}' added for process '{process_name}'"

def remove_watcher(name):
    data = _load_watchers()
    data["watchers"] = [w for w in data["watchers"] if w.get("name") != name]
    _save_watchers(data)
    return f"Watcher '{name}' removed"

def list_watchers():
    data = _load_watchers()
    return data.get("watchers", [])

def check_process(server_name, process_name):
    srv = _get_server(server_name)
    if not srv:
        return {"server": server_name, "process": process_name, "running": False, "error": "Server not found"}
    host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")
    out, rc = _run_ssh(
        host, user, key, f"pgrep -f {shlex.quote(process_name)} 2>/dev/null | wc -l"
    )
    try:
        count = int(out.strip())
    except:
        count = 0
    return {"server": server_name, "process": process_name, "running": count > 0, "instances": count}

def check_all_watchers():
    data = _load_watchers()
    results = []
    for w in data.get("watchers", []):
        if not w.get("enabled", True):
            continue
        server = w.get("server")
        process = w.get("process")
        alert_on = w.get("alert_on", "stop")

        if server:
            status = check_process(server, process)
        else:
            cfg = _load_config()
            status = None
            for name in cfg.get("servers", {}):
                s = check_process(name, process)
                if status is None:
                    status = {"results": []}
                status["results"].append(s)

        triggered = False
        if isinstance(status, dict):
            if "results" in status:
                per_server = status["results"]
                if alert_on == "stop" and per_server:
                    triggered = any(not r.get("running") for r in per_server)
                elif alert_on == "start" and per_server:
                    triggered = any(bool(r.get("running")) for r in per_server)
            elif alert_on == "stop":
                triggered = not status.get("running")
            elif alert_on == "start":
                triggered = bool(status.get("running"))

        if triggered:
            alert = {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "watcher": w["name"],
                "process": process,
                "alert": f"Process '{process}' {alert_on} detected"
            }
            data["alerts"].append(alert)

        results.append({"watcher": w["name"], "status": status, "triggered": triggered})

    data["alerts"] = data["alerts"][-100:]
    _save_watchers(data)
    return results

def watcher_alerts(limit=20):
    if limit <= 0:
        return []
    data = _load_watchers()
    return data.get("alerts", [])[-limit:]
