import json
import logging
import os
import re
import shlex
import stat
import tempfile
import time
import socket
import subprocess
import threading
import http.server
import hashlib
import secrets
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from .cmdlog import CommandLog
from .features import get_version
from .osprofile import get_profile
from .paths import state_file


logger = logging.getLogger(__name__)


# === 1. AUTO-DISCOVERY ===

def discover_network(subnet="192.168.1", port=9999, timeout=0.3):
    found = []
    base = subnet.rstrip(".")

    def scan_host(ip):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            if s.connect_ex((ip, port)) == 0:
                s.sendall(json.dumps({"action": "ping", "auth": ""}).encode())
                data = s.recv(4096)
                s.close()
                try:
                    resp = json.loads(data)
                    if resp.get("type") == "pong":
                        return {"ip": ip, "port": port, "status": "open"}
                except Exception:
                    return {"ip": ip, "port": port, "status": "open"}
            s.close()
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(max_workers=50) as pool:
        futures = [pool.submit(scan_host, f"{base}.{i}") for i in range(1, 255)]
        for f in futures:
            r = f.result()
            if r:
                found.append(r)
    return found


# === 2. BENCHMARK ===

def benchmark_cpu(duration=3):
    """Return CPU hashing throughput over the requested duration in seconds.

    The result contains a rounded operations-per-second `score` and the
    requested `duration`. Zero duration raises ZeroDivisionError; a negative
    duration skips the workload and returns a zero score.
    """
    import time as _t
    start = _t.time()
    count = 0
    while _t.time() - start < duration:
        # nosec B324 -- CPU benchmark filler; result is discarded and never used
        # for integrity or auth. The real fix is usedforsecurity=False, which is a
        # behavioural change and therefore left to the task that owns this file.
        hashlib.md5(str(count).encode()).hexdigest()  # nosec B324
        count += 1
    ops = count / duration
    return {"score": round(ops), "duration": duration}

def benchmark_disk(path=None, size_mb=10):
    directory = path or tempfile.gettempdir()
    data = os.urandom(size_mb * 1024 * 1024)
    # mkstemp opens with O_EXCL, so a pre-created symlink cannot redirect the
    # write at another user's file.
    fd, test_file = tempfile.mkstemp(
        prefix="_cm_bench_", suffix=".tmp", dir=directory
    )
    try:
        start = time.perf_counter()
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        write_time = max(time.perf_counter() - start, 1e-9)
        start = time.perf_counter()
        with open(test_file, "rb") as f:
            f.read()
        read_time = max(time.perf_counter() - start, 1e-9)
    finally:
        try:
            os.remove(test_file)
        except OSError:
            pass
    return {
        "write_mb_s": round(size_mb / write_time, 1),
        "read_mb_s": round(size_mb / read_time, 1),
        "write_time": round(write_time, 3),
        "read_time": round(read_time, 3),
    }

def benchmark_ram(size_mb=64):
    import time as _t
    start = _t.time()
    data = [bytearray(1024 * 1024) for _ in range(size_mb)]
    alloc_time = _t.time() - start
    start = _t.time()
    for chunk in data:
        chunk[0] = 0xFF
    access_time = _t.time() - start
    del data
    return {
        "alloc_time": round(alloc_time, 3),
        "access_time": round(access_time, 3),
        "size_mb": size_mb,
    }

REMOTE_BENCHMARK_SCRIPT = r"""
import hashlib, json, os, tempfile, time

start = time.perf_counter()
count = 0
while time.perf_counter() - start < 2:
    hashlib.md5(str(count).encode()).hexdigest()
    count += 1
cpu_score = round(count / max(time.perf_counter() - start, 1e-9))

data = os.urandom(10 * 1024 * 1024)
fd, path = tempfile.mkstemp(prefix="_cm_bench_", suffix=".tmp")
try:
    start = time.perf_counter()
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    write_s = max(time.perf_counter() - start, 1e-9)
    start = time.perf_counter()
    with open(path, "rb") as handle:
        handle.read()
    read_s = max(time.perf_counter() - start, 1e-9)
finally:
    try:
        os.remove(path)
    except OSError:
        pass

print(json.dumps({
    "cpu_score": cpu_score,
    "w": round(10 / write_s, 1),
    "r": round(10 / read_s, 1),
}))
"""


def run_full_benchmark(server_mgr=None, name=None):
    """Benchmark the named server, or this machine when no server is given.

    A remote failure raises instead of silently returning local numbers: the
    caller asked for that server's results and must not be handed this
    machine's. Local results are the only fallback, and only when no server was
    requested.
    """
    if server_mgr and name:
        command = "python3 -c " + shlex.quote(REMOTE_BENCHMARK_SCRIPT)
        result = server_mgr.execute(name, command)
        exit_code = result.get("exit_code")
        if exit_code != 0:
            detail = (result.get("stderr") or result.get("stdout") or "").strip()
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(
                f"benchmark failed on {name} (exit {exit_code}){suffix}"
            )
        output = (result.get("stdout") or "").strip()
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"benchmark on {name} returned invalid JSON: {output!r}"
            ) from exc
    return {"cpu": benchmark_cpu(2), "disk": benchmark_disk(), "ram": benchmark_ram(32)}


# === 3. SCHEDULE ===

class ScheduleManager:
    """Scheduled tasks with SQLite as the source of truth.

    The legacy ``.schedule.json`` file is kept as a compatible mirror, and
    any legacy data is imported once (persistent marker).
    """

    def __init__(self, schedule_file=None, storage=None, base_dir=None):
        """Load schedules and attempt a marker-guarded legacy import.

        If storage is omitted, create it in base_dir or the schedule file's
        parent directory; base_dir does not relocate the JSON file.
        Storage initialization errors propagate.
        """
        self.file = Path(schedule_file) if schedule_file else state_file(".schedule.json")
        self._schedules = self._load()
        if storage is None:
            from .storage import StorageManager
            base = Path(base_dir) if base_dir is not None else self.file.parent
            storage = StorageManager(base)
        self.storage = storage
        self._ensure_imported()

    def _load(self):
        if self.file.exists():
            try:
                return json.loads(self.file.read_text())
            except Exception:
                pass
        return {}

    def _save(self):
        self.file.write_text(json.dumps(self._schedules, indent=2))

    def _ensure_imported(self):
        """Import cached schedules unless marked, then refresh the mirror.

        Skip individual storage failures and attempt to mark the import even
        if some entries failed.
        """
        try:
            if self.storage.legacy_imported("schedules"):
                self._push_mirror()
                return
        except Exception:
            return
        ok = True
        for name, info in list(self._schedules.items()):
            if not isinstance(info, dict):
                continue
            try:
                self.storage.upsert_schedule(
                    name=name,
                    command=info.get("command"),
                    interval_seconds=info.get("interval", 3600),
                    enabled=info.get("enabled", True),
                    last_run=info.get("last_run"),
                    server=info.get("server"),
                    created=info.get("created"),
                    run_count=info.get("run_count", 0),
                )
            except Exception:
                ok = False
                continue
        if not ok:
            return
        try:
            self.storage.mark_legacy_imported("schedules")
        except Exception:
            pass
        self._push_mirror()

    def _push_mirror(self):
        """Refresh cached schedules and changed JSON from SQLite.

        Storage read failures leave the cache intact; mirror write failures
        are suppressed.
        """
        try:
            rows = {
                s["name"]: {
                    "command": s.get("command"),
                    "interval": s.get("interval_seconds", 3600),
                    "server": s.get("server"),
                    "created": s.get("created"),
                    "last_run": s.get("last_run"),
                    "run_count": s.get("run_count", 0),
                    "enabled": bool(s.get("enabled", True)),
                }
                for s in self.storage.list_schedules()
            }
        except Exception:
            return
        if rows != self._schedules:
            self._schedules = rows
            try:
                self._save()
            except Exception:
                pass

    def _sync_one(self, name):
        """Refresh a cached schedule if found in SQLite and save the mirror.

        Keep the cached entry on a missing row or read failure, and suppress
        mirror write failures.
        """
        try:
            for s in self.storage.list_schedules():
                if s["name"] == name:
                    self._schedules[name] = {
                        "command": s.get("command"),
                        "interval": s.get("interval_seconds", 3600),
                        "server": s.get("server"),
                        "created": s.get("created"),
                        "last_run": s.get("last_run"),
                        "run_count": s.get("run_count", 0),
                        "enabled": bool(s.get("enabled", True)),
                    }
                    break
        except Exception:
            pass
        try:
            self._save()
        except Exception:
            pass

    def add(self, name, command, interval_seconds=3600, server=None):
        """Add or replace an enabled schedule, resetting its run history.

        The interval is in seconds and server is an optional target name.
        Return True even if storage or mirror writes fail.
        """
        entry = {
            "command": command,
            "interval": interval_seconds,
            "server": server,
            "created": datetime.now().isoformat(),
            "last_run": None,
            "run_count": 0,
            "enabled": True,
        }
        try:
            self.storage.upsert_schedule(
                name=name, command=command, interval_seconds=interval_seconds,
                enabled=True, last_run=None, server=server,
                created=entry["created"], run_count=0,
            )
        except Exception:
            pass
        self._schedules[name] = entry
        self._sync_one(name)
        return True

    def remove(self, name):
        """Remove a schedule from storage and the local cache.

        Return whether the name was cached. Storage errors are suppressed;
        JSON serialization and file write errors propagate.
        """
        try:
            self.storage.remove_schedule(name)
        except Exception:
            pass
        if name in self._schedules:
            del self._schedules[name]
            self._save()
            return True
        return False

    def list_all(self):
        return self._schedules

    def get_next_run(self, name):
        s = self._schedules.get(name)
        if not s or not s["enabled"]:
            return None
        last = s.get("last_run")
        if not last:
            return "now"
        from datetime import timedelta
        last_dt = datetime.fromisoformat(last)
        next_dt = last_dt + timedelta(seconds=s["interval"])
        remaining = (next_dt - datetime.now()).total_seconds()
        if remaining <= 0:
            return "now"
        mins = int(remaining // 60)
        secs = int(remaining % 60)
        return f"{mins}m {secs}s"

    def toggle(self, name, enabled=None):
        """Set a cached schedule's enabled state, or invert it for None.

        Return False for an uncached name, otherwise True after saving.
        Storage errors are suppressed; JSON serialization and file write
        errors propagate.
        """
        if name in self._schedules:
            if enabled is None:
                enabled = not self._schedules[name]["enabled"]
            self._schedules[name]["enabled"] = enabled
            entry = self._schedules[name]
            try:
                self.storage.upsert_schedule(
                    name=name, command=entry.get("command"),
                    interval_seconds=entry.get("interval", 3600),
                    enabled=enabled, last_run=entry.get("last_run"),
                    server=entry.get("server"), created=entry.get("created"),
                    run_count=entry.get("run_count", 0),
                )
            except Exception:
                pass
            self._save()
            return True
        return False


# === 4. TELEGRAM / DISCORD NOTIFICATIONS ===

class NotifyManager:
    def __init__(self, notify_file=None):
        self.file = Path(notify_file) if notify_file else state_file(".notify.json")
        self._config = self._load()

    def _load(self):
        if self.file.exists():
            try:
                return json.loads(self.file.read_text())
            except Exception:
                pass
        return {"telegram": {}, "discord": {}}

    def _save(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.file.name}.", suffix=".tmp", dir=str(self.file.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._config, handle, indent=2)
            if os.name != "nt":
                try:
                    os.chmod(tmp_name, 0o600)
                except OSError:
                    pass
            os.replace(tmp_name, self.file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def setup_telegram(self, bot_token, chat_id):
        self._config["telegram"] = {"bot_token": bot_token, "chat_id": chat_id}
        self._save()

    def setup_discord(self, webhook_url):
        import urllib.parse
        parsed = urllib.parse.urlparse(str(webhook_url or "").strip())
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError("Discord webhook URL must start with https:// or http://")
        self._config["discord"] = {"webhook_url": str(webhook_url).strip()}
        self._save()

    def send_telegram(self, message):
        """Send a message to the configured Telegram chat with a 10-second timeout.

        Return True when the request succeeds, or False when credentials are
        missing or request preparation or delivery raises an exception.
        """
        t = self._config.get("telegram", {})
        if not t.get("bot_token") or not t.get("chat_id"):
            return False
        try:
            import urllib.request
            url = f"https://api.telegram.org/bot{t['bot_token']}/sendMessage"
            data = json.dumps({"chat_id": t["chat_id"], "text": message}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            # nosec B310 -- URL is the literal https://api.telegram.org prefix
            # above, so the scheme cannot vary and no file:/custom handler applies.
            urllib.request.urlopen(req, timeout=10)  # nosec B310
            return True
        except Exception:
            return False

    def send_discord(self, message):
        """Post a message to the configured Discord webhook with a 10-second timeout.

        Return True when the request succeeds, or False when the webhook URL is
        missing or request preparation or delivery raises an exception.
        """
        d = self._config.get("discord", {})
        if not d.get("webhook_url"):
            return False
        try:
            import urllib.parse
            import urllib.request
            parsed = urllib.parse.urlparse(str(d["webhook_url"]).strip())
            if parsed.scheme not in ("https", "http") or not parsed.netloc:
                return False
            data = json.dumps({"content": message}).encode()
            req = urllib.request.Request(d["webhook_url"], data=data, headers={"Content-Type": "application/json"})
            # nosec B310 -- scheme is restricted to http/https above, and
            # webhook_url comes from the operator's own local config.
            urllib.request.urlopen(req, timeout=10)  # nosec B310
            return True
        except Exception:
            return False

    def notify(self, message):
        results = {}
        results["telegram"] = self.send_telegram(message)
        results["discord"] = self.send_discord(message)
        return results

    def get_status(self):
        t = self._config.get("telegram", {})
        d = self._config.get("discord", {})
        return {
            "telegram": "configured" if t.get("bot_token") else "not configured",
            "discord": "configured" if d.get("webhook_url") else "not configured",
        }


# === 5. REST API ===

def load_api_key_file(path):
    """Read a stable API key from an owner-only file.

    Generated keys are per-run by design. Automation that cannot scrape the
    startup banner can keep a key in a file instead. On POSIX the file must not
    be group- or world-accessible.
    """
    key_path = Path(path).expanduser()
    try:
        info = key_path.stat()
    except FileNotFoundError as exc:
        raise ValueError(f"API key file not found: {key_path}") from exc
    except OSError as exc:
        raise ValueError(f"Could not read API key file {key_path}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"API key file is not a regular file: {key_path}")
    if os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError(
            f"API key file {key_path} is accessible by group or others; "
            f"run: chmod 600 {key_path}"
        )
    try:
        key = key_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"Could not read API key file {key_path}: {exc}") from exc
    if len(key) < 32:
        raise ValueError("API key file must contain at least 32 characters")
    return key


class CloudMeshAPI:
    def __init__(self, server_mgr=None, monitor=None, node_keys=None, port=8080,
                 api_key=None, enable_exec=False, exec_allowlist=None):
        self.server_mgr = server_mgr
        self.monitor = monitor
        self.node_keys = node_keys or {}
        self.port = port
        self._running = False
        self._server = None
        self.api_key = api_key or secrets.token_hex(32)
        self.enable_exec = bool(enable_exec)
        self.exec_allowlist = set(exec_allowlist) if exec_allowlist is not None else None
        self._auth_failures = {}
        self._auth_log_lock = threading.Lock()
        from cloudmesh.core.ddos import DDoSProtection
        self._ddos = DDoSProtection(rate_max=60, rate_window=60, ban_threshold=10)

    def _log_auth_failure(self, ip):
        """Log an API auth failure at most once per minute per address."""
        now = time.monotonic()
        with self._auth_log_lock:
            last = self._auth_failures.get(ip)
            if last is not None and now - last < 60:
                return
            self._auth_failures.pop(ip, None)
            self._auth_failures[ip] = now
            while len(self._auth_failures) > 1024:
                self._auth_failures.pop(next(iter(self._auth_failures)))
        logger.warning("API authentication failure from %s", ip)

    def _send_json(self, handler, status, payload):
        """Send a JSON response with the API security headers on every status."""
        body = json.dumps(payload, indent=2).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Frame-Options", "DENY")
        handler.end_headers()
        handler.wfile.write(body)

    def _handle(self, request):
        import urllib.parse
        parsed = urllib.parse.urlparse(request.path)
        path = parsed.path.rstrip("/")
        params = urllib.parse.parse_qs(parsed.query)

        api_key = request.headers.get("X-Api-Key", "")
        if not secrets.compare_digest(api_key, self.api_key):
            return {"error": "Unauthorized"}, 401

        if path == "/api/status":
            return {"status": "ok", "version": get_version().get("version", "unknown"), "time": datetime.now().isoformat()}
        elif path == "/api/health":
            return {
                "status": "healthy",
                "uptime": "ok",
                "version": get_version().get("version", "unknown"),
                "node_count": len(self.node_keys),
                "api_key_set": bool(self.api_key),
            }
        elif path == "/api/servers":
            servers = {}
            if self.server_mgr:
                for name in self.server_mgr.list_servers():
                    try:
                        m = self.monitor.get_all_metrics(name) if self.monitor else None
                        servers[name] = m
                    except Exception:
                        servers[name] = None
            return {"servers": servers}
        elif path == "/api/nodes":
            safe_nodes = {}
            for name, info in self.node_keys.items():
                safe_nodes[name] = {
                    "host": info.get("host", ""),
                    "port": info.get("port", 9999),
                }
            return {"nodes": safe_nodes}
        elif path.startswith("/api/exec/"):
            if not self.enable_exec:
                return {"error": "API exec is disabled; start with --enable-exec"}, 403
            server = urllib.parse.unquote(path.split("/")[-1])
            cmd = params.get("cmd", [""])[0]
            if not cmd:
                return {"error": "Missing cmd parameter"}
            if self.exec_allowlist is not None and cmd not in self.exec_allowlist:
                return {"error": "Command not in allowlist"}, 403
            blocked = ["rm -rf /", "mkfs", "> /dev/sda", "dd if=/dev/zero", ":(){:|:&};:"]
            for pattern in blocked:
                if pattern in cmd:
                    return {"error": f"Blocked dangerous command pattern: {pattern}"}
            if self.server_mgr and server in self.server_mgr.list_servers():
                try:
                    CommandLog().log("api:exec", f"{server}: {cmd}")
                    r = self.server_mgr.execute(server, cmd)
                    return {"output": r["stdout"], "exit_code": r["exit_code"]}
                except Exception as e:
                    return {"error": str(e)}
            return {"error": f"Server '{server}' not found"}
        elif path == "/api/acl/users":
            from cloudmesh.core.acl import list_users
            return {"users": list_users()}
        elif path == "/api/acl/roles":
            from cloudmesh.core.acl import list_roles
            return {"roles": list_roles()}
        return {"error": "Not found"}

    def start(self):
        api = self
        _api_key = self.api_key

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 10

            def do_GET(self):
                ip = self.client_address[0]
                allowed, reason = api._ddos.check_connection(ip)
                if not allowed:
                    api._send_json(self, 429, {"error": reason})
                    return
                try:
                    api_key = self.headers.get("X-Api-Key", "")
                    if not secrets.compare_digest(api_key, _api_key):
                        api._ddos.on_auth_failure(ip)
                        api._log_auth_failure(ip)
                        api._send_json(self, 401, {"error": "Unauthorized"})
                        return
                    api._ddos.on_auth_success(ip)
                    result = api._handle(self)
                    status = 200
                    if isinstance(result, tuple):
                        status = result[1]
                        result = result[0]
                    api._send_json(self, status, result)
                finally:
                    # A handler exception (including a client disconnect) must
                    # not leak the per-IP connection slot forever.
                    api._ddos.release_connection(ip)

            def log_message(self, format, *args):
                pass

        self._running = True
        server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        server.daemon_threads = True
        self._server = server
        self.port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return self.port

    def stop(self):
        self._running = False
        server = self._server
        self._server = None
        if server is not None:
            server.shutdown()
            server.server_close()


# === 6. CONFIG PROFILES ===

class ProfileManager:
    """Save and restore configuration snapshots without exposing secrets.

    Profiles hold the decrypted server configuration, so they are encrypted
    with the same Fernet key as ``config.json`` and written below the active
    CloudMesh base directory. Plaintext profiles from older releases are still
    readable; the next save rewrites them as ciphertext.
    """

    _NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

    def __init__(self, profiles_dir=None, security=None):
        from .storage import resolve_base_dir

        self._security = security
        if profiles_dir is None:
            base = security.base_dir if security is not None else resolve_base_dir()
            profiles_dir = Path(base) / ".profiles"
        self.dir = Path(profiles_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def security(self):
        if self._security is None:
            from .security import SecurityManager

            self._security = SecurityManager(self.dir.parent)
        return self._security

    def _path(self, name):
        if not isinstance(name, str) or not self._NAME.fullmatch(name):
            raise ValueError(
                "Profile names may contain only letters, digits, '.', '_' and '-'"
            )
        return self.dir / f"{name}.json"

    def list_profiles(self):
        return [f.stem for f in self.dir.glob("*.json")]

    def save_profile(self, name, config):
        target = self._path(name)
        token = self.security.fernet.encrypt(json.dumps(config, indent=2).encode())
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.dir, prefix=f".{name}.", suffix=".tmp"
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as profile_file:
                profile_file.write(token)
            os.replace(temporary_path, target)
            if os.name != "nt":
                target.chmod(0o600)
        finally:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass

    def load_profile(self, name):
        target = self._path(name)
        if not target.exists():
            return None
        raw = target.read_bytes()
        if raw.lstrip().startswith(b"{"):
            return json.loads(raw.decode())
        from cryptography.fernet import InvalidToken

        try:
            return json.loads(self.security.fernet.decrypt(raw).decode())
        except InvalidToken as exc:
            raise ValueError(f"Profile '{name}' cannot be decrypted") from exc

    def delete_profile(self, name):
        target = self._path(name)
        if target.exists():
            target.unlink()
            return True
        return False


# === 7. SECURITY AUDIT ===

def audit_server(server_mgr, name):
    checks = []
    try:
        info = server_mgr.get_server_info(name) or {}
    except Exception:
        info = {}
    audit_items = list(get_profile(info.get("os_type")).audit_checks())
    unreachable = False
    for label, cmd in audit_items:
        if unreachable:
            checks.append({"check": label, "result": "Unreachable", "risk": "unknown"})
            continue
        try:
            r = server_mgr.execute(name, cmd)
            exit_code = r.get("exit_code", -1)
            stderr = (r.get("stderr") or "").strip()
            if exit_code == -1 and "failed to connect" in stderr.lower():
                unreachable = True
                checks.append({"check": label, "result": "Unreachable", "risk": "unknown"})
                continue
            raw_out = (r.get("stdout") or "").strip()
            if exit_code != 0:
                output = "N/A"
            elif not raw_out:
                output = "Default (not explicitly set)"
            else:
                output = raw_out
            low_out = output.lower()
            risk = "low"
            if "root" in low_out and "yes" in low_out:
                risk = "high"
            elif output == "N/A":
                risk = "unknown"
            elif any(
                marker in low_out
                for marker in (
                    "no firewall found",
                    "status: inactive",
                    "not configured",
                    "pubkeyauthentication no",
                )
            ):
                risk = "medium"
            checks.append({"check": label, "result": output[:100], "risk": risk})
        except Exception:
            checks.append({"check": label, "result": "Error", "risk": "unknown"})
    return checks


# === 8. QUICK SSH ===

def quick_ssh(host, user="root", port=22, key=None):
    host_str = str(host or "").strip()
    user_str = str(user or "root").strip()
    if not host_str or host_str.startswith("-"):
        raise ValueError("Invalid SSH host")
    if not user_str or user_str.startswith("-"):
        raise ValueError("Invalid SSH user")
    port_num = int(port)
    if not 1 <= port_num <= 65535:
        raise ValueError("Invalid SSH port")
    cmd_parts = ["ssh"]
    if port_num != 22:
        cmd_parts.extend(["-p", str(port_num)])
    if key:
        cmd_parts.extend(["-i", shlex.quote(str(key))])
    cmd_parts.append(shlex.quote(f"{user_str}@{host_str}"))
    return " ".join(cmd_parts)


# === 9. COMMAND TEMPLATES ===

class TemplateManager:
    """Command templates with SQLite as the source of truth.

    The legacy ``.templates.json`` file is kept as a compatible mirror, and
    any legacy data is imported once (persistent marker).
    """

    def __init__(self, templates_file=None, storage=None, base_dir=None):
        """Load templates and attempt a marker-guarded legacy import.

        If storage is omitted, create it in base_dir or the template file's
        parent directory; base_dir does not relocate the JSON file.
        Storage initialization errors propagate.
        """
        self.file = Path(templates_file) if templates_file else state_file(".templates.json")
        self._templates = self._load()
        if storage is None:
            from .storage import StorageManager
            base = Path(base_dir) if base_dir is not None else self.file.parent
            storage = StorageManager(base)
        self.storage = storage
        self._ensure_imported()

    def _load(self):
        if self.file.exists():
            try:
                return json.loads(self.file.read_text())
            except Exception:
                pass
        return {}

    def _save(self):
        self.file.write_text(json.dumps(self._templates, indent=2))

    def _ensure_imported(self):
        """Import cached templates unless marked, then refresh the mirror.

        Accept command strings or dictionaries with template metadata.
        Skip individual storage failures and attempt to mark the import
        even if some entries failed.
        """
        try:
            if self.storage.legacy_imported("templates"):
                self._push_mirror()
                return
        except Exception:
            return
        ok = True
        for name, data in list(self._templates.items()):
            try:
                if isinstance(data, dict):
                    command = data.get("command", "")
                    description = data.get("description", "")
                    created = data.get("created")
                else:
                    command, description, created = str(data), "", None
                self.storage.upsert_template(
                    name=name, command=command, description=description, created=created
                )
            except Exception:
                ok = False
                continue
        if not ok:
            return
        try:
            self.storage.mark_legacy_imported("templates")
        except Exception:
            pass
        self._push_mirror()

    def _push_mirror(self):
        """Refresh cached templates and changed JSON from SQLite.

        Storage read failures leave the cache intact; mirror write failures
        are suppressed.
        """
        try:
            rows = {
                t["name"]: {
                    "command": t.get("command", ""),
                    "description": t.get("description", ""),
                    "created": t.get("created"),
                }
                for t in self.storage.list_templates()
            }
        except Exception:
            return
        if rows != self._templates:
            self._templates = rows
            try:
                self._save()
            except Exception:
                pass

    def add(self, name, command, description=""):
        """Add or replace a template with a new creation timestamp.

        Update the cache and JSON mirror even if the storage write fails.
        JSON serialization and file write errors propagate.
        """
        entry = {"command": command, "description": description, "created": datetime.now().isoformat()}
        try:
            self.storage.upsert_template(
                name=name, command=command, description=description, created=entry["created"]
            )
        except Exception:
            pass
        self._templates[name] = entry
        self._save()

    def get(self, name):
        return self._templates.get(name)

    def list_all(self):
        return self._templates

    def remove(self, name):
        """Remove a template from storage and the local cache.

        Return whether the name was cached. Storage errors are suppressed;
        JSON serialization and file write errors propagate.
        """
        try:
            self.storage.remove_template(name)
        except Exception:
            pass
        if name in self._templates:
            del self._templates[name]
            self._save()
            return True
        return False

    def render(self, name, **kwargs):
        t = self._templates.get(name)
        if not t:
            return None
        cmd = t["command"]
        for k, v in kwargs.items():
            cmd = cmd.replace(f"{{{k}}}", str(v))
        return cmd


# === 10. NETWORK MAP ===

def generate_network_map(server_mgr, node_keys=None):
    nodes = []
    if server_mgr:
        for name in server_mgr.list_servers():
            info = server_mgr.get_server_info(name)
            nodes.append({
                "name": name, "type": "server",
                "host": info["host"], "user": info["user"],
                "status": info.get("status", "unknown"),
            })
    if node_keys:
        for name, info in node_keys.items():
            nodes.append({
                "name": name, "type": "node",
                "host": info["host"], "port": info.get("port", 9999),
                "status": "configured",
            })
    return nodes
