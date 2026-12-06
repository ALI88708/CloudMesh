import json, os, time, signal
from cloudmesh.core.ssh_util import run_ssh
from cloudmesh.core.osprofile import get_profile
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

def _profile_for(server):
    info = server or {}
    return get_profile(info.get("os_type"))

def _history_file():
    return os.path.join(_data_dir(), "resource_history.json")

def _load_history():
    p = _history_file()
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}

def _save_history(data):
    os.makedirs(_data_dir(), exist_ok=True)
    with open(_history_file(), "w") as f:
        json.dump(data, f, indent=2)

def snapshot(server_name=None):
    cfg = _load_config()
    history = _load_history()
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")

    targets = []
    if server_name:
        srv = _get_server(server_name)
        if srv:
            targets = [(server_name, srv)]
    else:
        for section in ["servers", "nodes"]:
            for name, srv in cfg.get(section, {}).items():
                targets.append((name, srv))

    for name, srv in targets:
        host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")
        profile = _profile_for(srv)
        cpu_out, cpu_rc = _run_ssh(host, user, key, profile.cpu_cmd())
        ram_out, ram_rc = _run_ssh(host, user, key, profile.ram_cmd())
        disk_out, disk_rc = _run_ssh(host, user, key, profile.disk_cmd())
        cpu = profile.parse_cpu(cpu_out) if cpu_rc == 0 else None
        ram = profile.parse_ram(ram_out) if ram_rc == 0 else None
        disk = profile.parse_disk(disk_out) if disk_rc == 0 else None
        ram_pct = ram.get("percent") if isinstance(ram, dict) else None
        disk_pct = disk.get("percent") if isinstance(disk, dict) else None
        if cpu is None or ram_pct is None or disk_pct is None:
            continue

        if name not in history:
            history[name] = []
        history[name].append({
            "time": timestamp,
            "cpu": float(cpu),
            "ram": float(ram_pct),
            "disk": int(disk_pct),
        })
        history[name] = history[name][-1000:]

    _save_history(history)
    return f"Snapshot saved at {timestamp}"

def show_history(server_name, metric=None, limit=20):
    history = _load_history()
    if server_name not in history:
        return f"No history for {server_name}"
    if limit <= 0:
        return []

    entries = history[server_name][-limit:]
    return entries

def summary(server_name):
    history = _load_history()
    if server_name not in history:
        return {"server": server_name, "error": "No data"}

    entries = history[server_name]
    if not entries:
        return {"server": server_name, "error": "No data"}

    cpus = [e["cpu"] for e in entries]
    rams = [e["ram"] for e in entries]
    disks = [e["disk"] for e in entries]

    return {
        "server": server_name,
        "samples": len(entries),
        "first": entries[0]["time"],
        "last": entries[-1]["time"],
        "cpu": {"min": min(cpus), "max": max(cpus), "avg": sum(cpus) / len(cpus)},
        "ram": {"min": min(rams), "max": max(rams), "avg": sum(rams) / len(rams)},
        "disk": {"min": min(disks), "max": max(disks), "latest": disks[-1]}
    }

def clear_history(server_name=None):
    history = _load_history()
    if server_name:
        history.pop(server_name, None)
    else:
        history = {}
    _save_history(history)
    return "History cleared"


# === Auto-record background recording ===

def _auto_pid_file():
    return os.path.join(_data_dir(), ".reshistory_auto.pid")


def _auto_loop(interval):
    while True:
        try:
            snapshot()
        except Exception:
            pass
        time.sleep(interval)


def start_auto(interval=60):
    status = auto_status()
    if status.get("running"):
        return f"Auto-recording already running (PID {status.get('pid')})"
    import subprocess
    import sys
    pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    code = (
        "import sys; sys.path.insert(0, %r); "
        "from cloudmesh.core.reshistory import _auto_loop; "
        "_auto_loop(%d)" % (pkg_root, int(interval))
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    os.makedirs(_data_dir(), exist_ok=True)
    with open(_auto_pid_file(), "w") as f:
        f.write(str(proc.pid))
    return f"Auto-recording started (PID {proc.pid}, every {interval}s)"


def auto_status():
    pid_file = _auto_pid_file()
    if not os.path.exists(pid_file):
        return {"running": False, "pid": None}
    with open(pid_file) as f:
        pid = f.read().strip()
    if not pid:
        return {"running": False, "pid": None}
    try:
        parsed_pid = int(pid)
        os.kill(parsed_pid, 0)
        return {"running": True, "pid": parsed_pid}
    except PermissionError:
        return {"running": True, "pid": parsed_pid}
    except (OSError, ProcessLookupError, ValueError):
        try:
            os.remove(pid_file)
        except OSError:
            pass
        return {"running": False, "pid": None}


def stop_auto():
    status = auto_status()
    if not status.get("running"):
        return "Auto-recording is not running"
    pid = status["pid"]
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        os.remove(_auto_pid_file())
    except OSError:
        pass
    return f"Auto-recording stopped (PID {pid})"
