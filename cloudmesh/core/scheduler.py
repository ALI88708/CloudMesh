import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from cloudmesh.core.health import ServerHealthStore
except ImportError:  # `cd cloudmesh && pytest tests`
    from core.health import ServerHealthStore


class TaskScheduler:
    def __init__(
        self,
        server_manager,
        resource_monitor,
        health_store=None,
        failure_threshold=3,
        circuit_cooldown=60,
    ):
        self.server_mgr = server_manager
        self.monitor = resource_monitor
        self.health = health_store or ServerHealthStore()
        self.failure_threshold = failure_threshold
        self.circuit_cooldown = circuit_cooldown
        self._tasks = {}
        self._active = {}
        self._active_lock = threading.Lock()
        self._rotation = 0

    def get_distribution_plan(self, tasks, server_names=None):
        if not tasks:
            return {}
        if server_names is None:
            server_names = self.server_mgr.list_servers()
        healthy_servers = [
            name
            for name in dict.fromkeys(server_names or [])
            if self.health.is_available(name)
        ]
        if not healthy_servers:
            return {}

        all_metrics = {}
        for name in healthy_servers:
            try:
                metrics = self.monitor.get_all_metrics(name)
                weight = self.monitor.calculate_weight(metrics)
                all_metrics[name] = {"metrics": metrics, "weight": weight}
            except Exception:
                all_metrics[name] = {"metrics": None, "weight": 0}

        total_weight = sum(s["weight"] for s in all_metrics.values())
        if total_weight == 0:
            total_weight = len(all_metrics)

        plan = {}
        remaining_tasks = list(range(len(tasks)))

        sorted_servers = sorted(all_metrics.items(), key=lambda x: x[1]["weight"], reverse=True)

        for name, data in sorted_servers:
            if not remaining_tasks:
                break
            weight = data["weight"]
            if weight <= 0:
                continue
            proportion = weight / total_weight
            num_tasks = max(1, round(len(tasks) * proportion))
            assigned = remaining_tasks[:num_tasks]
            remaining_tasks = remaining_tasks[num_tasks:]
            plan[name] = {
                "tasks": [tasks[i] for i in assigned],
                "weight": weight,
                "proportion": round(proportion * 100, 1),
                "metrics": data["metrics"],
            }

        while remaining_tasks:
            for name, _ in sorted_servers:
                if not remaining_tasks:
                    break
                task_idx = remaining_tasks.pop(0)
                if name not in plan:
                    plan[name] = {"tasks": [], "weight": 0, "proportion": 0, "metrics": None}
                plan[name]["tasks"].append(tasks[task_idx])

        return plan

    def _reserve(self, name):
        """Mark one command as active before selecting another target."""
        with self._active_lock:
            self._active[name] = self._active.get(name, 0) + 1

    def _release(self, name):
        """Release one active command slot, never going below zero."""
        with self._active_lock:
            remaining = self._active.get(name, 0) - 1
            self._active[name] = max(0, remaining)

    def active_load(self):
        """Return the number of commands currently executing per server."""
        with self._active_lock:
            names = set(self._active) | set(self.server_mgr.list_servers())
            return {name: self._active.get(name, 0) for name in names}

    def _candidates(self, server_names):
        """Sort healthy targets by active load, then weight, then rotation."""
        names = list(dict.fromkeys(server_names))
        if not names:
            return [], {}
        available = [name for name in names if self.health.is_available(name)]
        if not available:
            return [], {}
        weights = {}
        for name in available:
            try:
                weights[name] = self.monitor.calculate_weight(
                    self.monitor.get_all_metrics(name)
                )
            except Exception:
                weights[name] = 0
        with self._active_lock:
            offset = self._rotation
            self._rotation += 1
            active = dict(self._active)
        order = {name: idx for idx, name in enumerate(names)}
        available.sort(
            key=lambda name: (
                active.get(name, 0),
                -weights[name],
                (order[name] - offset) % len(names),
            )
        )
        return available, weights

    def run_on_best(self, command, timeout=None):
        """Run on the least-active healthy server, rotating equal choices."""
        candidates, weights = self._candidates(self.server_mgr.list_servers())
        if not candidates:
            return {"success": False, "error": "No healthy servers available"}
        name = candidates[0]
        result = self._execute_on(name, command, timeout)
        response = {
            "success": result["success"],
            "server": name,
            "weight": weights[name],
            "output": result["output"],
            "error": result["error"],
        }
        if "timed_out" in result:
            response["timed_out"] = result["timed_out"]
        return response

    def distribute_command(
        self,
        command,
        server_names=None,
        max_workers=10,
        timeout=None,
        on_result=None,
    ):
        """Run one command on every target, concurrently but bounded.

        Returns one result per distinct target, in the order the targets were
        given. Each result carries `success`, `exit_code`, `output`, and
        `error`; a target that raised or timed out is a failure rather than an
        omitted entry. `on_result(name, result)` fires as each target finishes
        so a caller can stream progress, and a reporting error never fails the
        run. `max_workers=1` keeps the old sequential behavior.
        """
        if server_names is None:
            server_names = self.server_mgr.list_servers()

        names = list(dict.fromkeys(server_names))
        if not names:
            return {}

        results = {name: None for name in names}

        def run_one(name):
            return name, self._execute_on(name, command, timeout)

        workers = max(1, min(int(max_workers or 1), len(names)))
        if workers == 1:
            for name in names:
                _, result = run_one(name)
                results[name] = result
                self._notify(on_result, name, result)
            return results

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run_one, name) for name in names]
            for future in as_completed(futures):
                name, result = future.result()
                results[name] = result
                self._notify(on_result, name, result)
        return results

    def _execute_on(self, name, command, timeout):
        """Run one target and normalize both success and failure."""
        if not self.health.is_available(name):
            return {
                "success": False,
                "exit_code": None,
                "output": "",
                "error": "circuit breaker open; target skipped",
                "skipped": True,
            }

        started = time.monotonic()
        self._reserve(name)
        try:
            if timeout is None:
                result = self.server_mgr.execute(name, command)
            else:
                result = self.server_mgr.execute(name, command, timeout=timeout)
            success = result["exit_code"] == 0
            latency = time.monotonic() - started
            if success:
                self.health.record_success(name, latency=latency)
            else:
                self.health.record_failure(
                    name,
                    result.get("stderr") or f"exit {result['exit_code']}",
                    latency=latency,
                    threshold=self.failure_threshold,
                    cooldown=self.circuit_cooldown,
                )
            return {
                "success": success,
                "exit_code": result["exit_code"],
                "output": result.get("stdout", ""),
                "error": result.get("stderr") if not success else None,
            }
        except Exception as exc:
            timed_out = isinstance(exc, (TimeoutError, socket.timeout))
            detail = str(exc).strip()
            if timed_out and timeout is not None:
                detail = f"timed out after {timeout:g}s"
            detail = detail or exc.__class__.__name__
            self.health.record_failure(
                name,
                detail,
                latency=time.monotonic() - started,
                threshold=self.failure_threshold,
                cooldown=self.circuit_cooldown,
            )
            return {
                "success": False,
                "exit_code": None,
                "output": "",
                "error": detail,
                "timed_out": timed_out,
            }
        finally:
            self._release(name)

    @staticmethod
    def _notify(callback, name, result):
        """Report one finished target without letting the report fail the run."""
        if callback is None:
            return
        try:
            callback(name, result)
        except Exception:
            pass

    def get_status_summary(self):
        servers_metrics = self.monitor.get_all_servers_metrics()
        total_cpu_free = 0
        total_ram_free = 0
        total_disk_free = 0
        connected = 0

        for name, data in servers_metrics.items():
            if data["metrics"] is None:
                continue
            connected += 1
            m = data["metrics"]
            cpu = m.get("cpu_percent")
            if cpu is not None:
                total_cpu_free += 100 - cpu
            ram = m.get("ram") or {}
            total_ram_free += ram.get("free_gb", 0)
            disk = m.get("disk") or {}
            total_disk_free += disk.get("free_gb", 0)

        return {
            "total_servers": len(servers_metrics),
            "connected_servers": connected,
            "total_cpu_free": round(total_cpu_free, 1),
            "total_ram_free_gb": round(total_ram_free, 1),
            "total_disk_free_gb": round(total_disk_free, 1),
            "servers": servers_metrics,
        }

    def slice_files(self, file_list, server_names=None):
        if not file_list:
            return {}
        if server_names is None:
            server_names = self.server_mgr.list_servers()
        if not server_names:
            return {"unassigned": file_list}
        healthy_servers = [
            name
            for name in dict.fromkeys(server_names)
            if self.health.is_available(name)
        ]
        if not healthy_servers:
            return {"unassigned": list(file_list)}

        all_metrics = {}
        for name in healthy_servers:
            try:
                metrics = self.monitor.get_all_metrics(name)
                weight = self.monitor.calculate_weight(metrics)
                all_metrics[name] = {"metrics": metrics, "weight": weight}
            except Exception:
                all_metrics[name] = {"metrics": None, "weight": 0}

        total_weight = sum(s["weight"] for s in all_metrics.values())
        if total_weight == 0:
            total_weight = len(all_metrics)

        sorted_servers = sorted(all_metrics.items(), key=lambda x: x[1]["weight"], reverse=True)
        plan = {}
        remaining = list(file_list)

        for name, data in sorted_servers:
            if not remaining:
                break
            weight = data["weight"]
            if weight <= 0:
                continue
            proportion = weight / total_weight
            count = max(1, round(len(file_list) * proportion))
            assigned = remaining[:count]
            remaining = remaining[count:]
            plan[name] = {
                "files": assigned,
                "count": len(assigned),
                "proportion": round(proportion * 100, 1),
                "weight": weight,
            }

        while remaining:
            for name, _ in sorted_servers:
                if not remaining:
                    break
                f = remaining.pop(0)
                if name not in plan:
                    plan[name] = {"files": [], "count": 0, "proportion": 0, "weight": 0}
                plan[name]["files"].append(f)
                plan[name]["count"] += 1

        return plan

    def run_on_best_with_failover(self, command, max_retries=2, timeout=None):
        """Try healthy targets in load order until one confirms success."""
        candidates, _ = self._candidates(self.server_mgr.list_servers())
        if not candidates:
            return {"success": False, "error": "No healthy servers available", "attempts": 0}

        retries = max(0, int(max_retries))
        last_error = "All attempts failed"
        last_server = candidates[0]
        attempts = 0
        for name in candidates:
            if attempts >= retries + 1:
                break
            result = self._execute_on(name, command, timeout)
            if result.get("skipped"):
                continue
            attempts += 1
            last_server = name
            if result["success"]:
                return {
                    "success": True,
                    "server": name,
                    "output": result["output"],
                    "attempts": attempts,
                }
            last_error = result["error"] or last_error

        if attempts == 0:
            return {"success": False, "error": "No healthy servers available", "attempts": 0}

        return {
            "success": False,
            "server": last_server,
            "error": last_error,
            "attempts": attempts,
        }
