"""Persistent per-server health used by the scheduler's circuit breaker."""

import json
import os
import tempfile
import threading
import time
from pathlib import Path

try:
    from cloudmesh.core.paths import base_dir as default_base_dir
except ImportError:  # `cd cloudmesh && pytest tests`
    from core.paths import base_dir as default_base_dir


class ServerHealthStore:
    """Track failures and circuit state without coupling them to server records.

    `ServerHealthStore()` is an in-memory store for embedders and tests.
    Passing a base directory enables the persistent `.server_health.json`
    store, so a circuit opened by one CLI process is honoured by the next.
    """

    def __init__(self, base_dir=None):
        self.persistent = base_dir is not None
        self.path = (
            Path(base_dir) / ".server_health.json"
            if self.persistent
            else Path(default_base_dir()) / ".server_health.json"
        )
        self._data = {}
        self._lock = threading.RLock()
        if self.persistent:
            self._data = self._read()

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self):
        if not self.persistent:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=".server_health.", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, indent=2, sort_keys=True)
            os.replace(temporary, self.path)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _now(now):
        return time.time() if now is None else now

    def _entry(self, name):
        return self._data.setdefault(
            name,
            {
                "failures": 0,
                "circuit_open_until": 0,
                "last_error": None,
                "last_latency_ms": None,
            },
        )

    def record_failure(self, name, error, latency=None, now=None, threshold=3, cooldown=60):
        """Record one failed execution and open the circuit at the threshold."""
        current = self._now(now)
        with self._lock:
            entry = self._entry(name)
            entry["failures"] = int(entry.get("failures", 0)) + 1
            entry["last_error"] = str(error)
            if latency is not None:
                entry["last_latency_ms"] = round(latency * 1000, 1)
            if entry["failures"] >= threshold:
                entry["circuit_open_until"] = current + cooldown
            self._write()

    def record_success(self, name, latency=None, now=None):
        """Close the circuit after a confirmed successful execution."""
        self._now(now)  # Keep the success/failure call signatures symmetric.
        with self._lock:
            entry = self._entry(name)
            entry["failures"] = 0
            entry["circuit_open_until"] = 0
            entry["last_error"] = None
            if latency is not None:
                entry["last_latency_ms"] = round(latency * 1000, 1)
            self._write()

    def is_available(self, name, now=None):
        """Return whether a server may receive new work right now."""
        current = self._now(now)
        with self._lock:
            entry = self._data.get(name) or {}
            return entry.get("circuit_open_until", 0) <= current

    def snapshot(self, now=None):
        """Return a copy of all health entries with computed circuit state."""
        current = self._now(now)
        with self._lock:
            result = {}
            for name, stored in self._data.items():
                entry = dict(stored)
                opens_at = entry.get("circuit_open_until", 0)
                if opens_at > current:
                    entry["state"] = "open"
                elif opens_at:
                    entry["state"] = "half-open"
                else:
                    entry["state"] = "closed"
                result[name] = entry
            return result
