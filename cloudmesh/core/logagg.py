import json, os, subprocess, re, shlex
from datetime import datetime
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

def _default_log_path(server):
    """Return the first log path the server's OS profile declares."""
    info = server or {}
    return get_profile(info.get("os_type")).log_paths()[0]

def _line_count(value):
    count = int(value)
    if count < 0:
        raise ValueError("line count must not be negative")
    return count


def get_logs(server_name, log_file=None, lines=50, search=None, severity=None):
    srv = _get_server(server_name)
    if not srv:
        return f"Server '{server_name}' not found"
    host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")
    if log_file is None:
        log_file = _default_log_path(srv)
    count = _line_count(lines)
    quoted_log = shlex.quote(log_file)

    cmd = f"tail -n {count} {quoted_log} 2>/dev/null"
    pattern = search or severity
    if pattern:
        cmd = (
            f"grep -i -e {shlex.quote(pattern)} {quoted_log} 2>/dev/null "
            f"| tail -n {count}"
        )

    out, rc = _run_ssh(host, user, key, cmd)
    return out if rc == 0 else f"Failed to read {log_file}"

def list_logs(server_name):
    srv = _get_server(server_name)
    if not srv:
        return f"Server '{server_name}' not found"
    host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")

    out, _ = _run_ssh(host, user, key, "ls -lhS /var/log/*.log /var/log/syslog* /var/log/messages* 2>/dev/null | head -20")
    return out

def aggregate_logs(log_files=None, search=None, lines=100):
    cfg = _load_config()
    if not log_files:
        log_files = ["/var/log/syslog", "/var/log/auth.log"]

    count = _line_count(lines)
    results = []
    for section in ["servers", "nodes"]:
        for name, srv in cfg.get(section, {}).items():
            host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")
            for lf in log_files:
                quoted_log = shlex.quote(lf)
                cmd = f"tail -n {count} {quoted_log} 2>/dev/null"
                if search:
                    cmd = (
                        f"grep -i -e {shlex.quote(search)} {quoted_log} 2>/dev/null "
                        f"| tail -n {count}"
                    )
                out, rc = _run_ssh(host, user, key, cmd)
                if out and rc == 0:
                    results.append({"server": name, "log": lf, "entries": out.split("\n")})
    return results

def follow_log(server_name, log_file=None):
    srv = _get_server(server_name)
    if not srv:
        return f"Server '{server_name}' not found"
    host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")
    if log_file is None:
        log_file = _default_log_path(srv)
    cmd = f"tail -n 50 {shlex.quote(log_file)} 2>/dev/null"
    try:
        from cloudmesh.core.ssh_util import build_ssh_cmd
        ssh_cmd = build_ssh_cmd(host, user, key, cmd, extra_flags=[])
        proc = subprocess.Popen(ssh_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        lines = []
        try:
            for _ in range(50):
                line = proc.stdout.readline()
                if not line:
                    break
                lines.append(line.strip())
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
            if hasattr(proc, "wait"):
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            if proc.stdout is not self_stream_guard(proc) and hasattr(proc.stdout, "close"):
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        return "\n".join(lines)
    except Exception as e:
        return str(e)


def self_stream_guard(proc):
    return proc

def available_logs(server_name):
    srv = _get_server(server_name)
    if not srv:
        return f"Server '{server_name}' not found"
    host, user, key = srv.get("host"), srv.get("user", "root"), srv.get("key", "")
    out, _ = _run_ssh(host, user, key, "ls /var/log/ 2>/dev/null")
    return out.split("\n") if out else []


def _sources_file():
    """Return the path to the log sources JSON file."""
    return os.path.join(_data_dir(), "logagg_sources.json")


def _load_sources():
    """Load the list of configured log sources from disk."""
    p = _sources_file()
    if os.path.exists(p):
        try:
            with open(p) as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            pass
    return []


def _save_sources(sources):
    """Persist the list of configured log sources to disk."""
    os.makedirs(_data_dir(), exist_ok=True)
    with open(_sources_file(), "w") as f:
        json.dump(sources, f, indent=2)


def _parse_since(since):
    """Parse a relative time string like '1h' or '30m' into seconds."""
    if not since:
        return None
    m = re.match(r"^\s*(\d+)\s*([smhd]?)\s*$", str(since).lower())
    if not m:
        return None
    num, unit = int(m.group(1)), m.group(2) or "h"
    return num * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def _to_entries(server, log, text, level=None):
    """Convert raw log text into a list of structured entry dicts."""
    entries = []
    for i, line in enumerate((text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        detected = "info"
        low = line.lower()
        if "error" in low or "fail" in low or "critical" in low:
            detected = "error"
        elif "warn" in low:
            detected = "warn"
        elif "debug" in low:
            detected = "debug"
        entries.append({
            "server": server, "log": log, "level": level or detected,
            "message": line, "index": i,
        })
    return entries


class LogAggregator:
    """Adapter exposing the CLI-facing log API over the functions above."""

    def add_source(self, server=None, path=None, tag="default"):
        """Register a log source for a server under the given tag."""
        if not path:
            return "Specify a log path with --path"
        sources = _load_sources()
        entry = {"tag": tag, "server": server or "all", "path": path}
        sources = [s for s in sources if s.get("tag") != tag]
        sources.append(entry)
        _save_sources(sources)
        return f"Source '{tag}' added ({entry['server']}:{path})"

    def list_sources(self):
        """Return the list of configured log sources."""
        return _load_sources()

    def _resolve(self, source):
        """Resolve a source tag/name to [(server, path)]."""
        if source:
            for s in _load_sources():
                if s.get("tag") == source or s.get("server") == source:
                    return [(s.get("server"), s.get("path"))]
        if source:
            return [(source, "/var/log/syslog")]
        return [(None, "/var/log/syslog")]

    def search(self, pattern, source=None, since="1h", limit=50):
        """Search log entries matching a pattern across a source's servers."""
        try:
            limit = max(int(limit), 1)
        except (TypeError, ValueError):
            limit = 50
        out = []
        for server, path in self._resolve(source):
            if server in (None, "all"):
                for r in aggregate_logs([path], search=pattern, lines=limit):
                    out.extend(_to_entries(r["server"], r["log"], "\n".join(r["entries"])))
            else:
                text = get_logs(server, path, lines=limit, search=pattern)
                if isinstance(text, str) and "not found" not in text and "Failed" not in text:
                    out.extend(_to_entries(server, path, text))
        return out[:limit]

    def filter_logs(self, source=None, level="info", since="1h", limit=50):
        """Return log entries from a source filtered by severity level."""
        try:
            limit = max(int(limit), 1)
        except (TypeError, ValueError):
            limit = 50
        out = []
        for server, path in self._resolve(source):
            if server in (None, "all"):
                for r in aggregate_logs([path], lines=limit):
                    out.extend(_to_entries(r["server"], r["log"], "\n".join(r["entries"])))
            else:
                text = get_logs(server, path, lines=limit)
                if isinstance(text, str) and "not found" not in text and "Failed" not in text:
                    out.extend(_to_entries(server, path, text))
        want = (level or "info").lower()
        out = [e for e in out if e["level"] == want]
        return out[:limit]

    def subscribe(self, source=None, filter=None, interval=2):  # noqa: A002 - CLI flag name
        """Follow a log source in near real time, optionally filtering lines."""
        server, path = self._resolve(source)[0]
        if server in (None, "all"):
            return "Subscribe needs a concrete server: --source SERVER"
        text = follow_log(server, path)
        if filter:
            text = "\n".join(l for l in (text or "").splitlines() if filter.lower() in l.lower())
        return text or "(no output)"

    def stats(self):
        """Return a summary of line counts per configured log source."""
        counts = {}
        total = 0
        for s in _load_sources():
            server = s.get("server")
            path = s.get("path")
            if server in (None, "all"):
                n = sum(
                    len(r.get("entries", []))
                    for r in aggregate_logs([path], lines=200)
                )
            else:
                text = get_logs(server, path, lines=200)
                if (
                    isinstance(text, str)
                    and not text.startswith(f"Server '{server}' not found")
                    and not text.startswith("Failed to read ")
                ):
                    n = len([ln for ln in text.splitlines() if ln.strip()])
                else:
                    n = 0
            counts[s.get("tag")] = n
            total += n
        lines = [f"{tag}: {n} line(s)" for tag, n in counts.items()]
        lines.append(f"total: {total} line(s)")
        return "\n".join(lines) if counts else "No log sources configured"

    def clear(self, source=None):
        """Remove a specific log source, or all sources if none is given."""
        if not source:
            _save_sources([])
            return "All log sources cleared"
        sources = [s for s in _load_sources() if s.get("tag") != source and s.get("server") != source]
        _save_sources(sources)
        return f"Source '{source}' cleared"
