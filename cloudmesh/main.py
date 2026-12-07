import argparse
import math
import re
import sys
import os
import json
import secrets
import sqlite3
import subprocess
import tempfile
import shlex
import inspect
import time
import concurrent.futures
from datetime import datetime
from pathlib import Path

# Allow running as `cd cloudmesh && python main.py` (CI) as well as
# `python -m cloudmesh.main` from the repo root and the installed `cm` entry
# point. When executed as a script from inside cloudmesh/, the top-level
# `cloudmesh` package is not otherwise importable (no install in CI).
_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich import box

from cloudmesh.core.security import SecurityManager, private_mode_ok
from cloudmesh.core.storage import resolve_base_dir
from cloudmesh.core.server import ServerManager
from cloudmesh.core.monitor import ResourceMonitor
from cloudmesh.core.drain import DrainRegistry
from cloudmesh.core.wait import wait_for_conditions
from cloudmesh.core.scheduler import TaskScheduler
from cloudmesh.core.health import ServerHealthStore
from cloudmesh.core.dashboard import Dashboard
from cloudmesh.core.transfer import FileTransfer
from cloudmesh.core.history import HistoryManager
from cloudmesh.core.deploy import PackageDeployer
from cloudmesh.core.alerts import AlertManager
from cloudmesh.core.groups import GroupsManager
from cloudmesh.core.cmdlog import CommandLog
from cloudmesh.core.sync import DirectorySync
from cloudmesh.core.service import ServiceMode
from cloudmesh.core.node_client import NodeClient, save_private_json
from cloudmesh.core.node_relay import (
    NodeRelayStore,
    RelayAdminClient,
    RelayError,
    RelayProfileStore,
    RelayProvisioner,
    split_relay_url,
)
from cloudmesh.node.cloudmesh_relay import DEFAULT_RELAY_PORT, init_relay, serve_relay
from cloudmesh.core.task_queue import SmartTaskQueue, WorkerAlreadyRunningError
from cloudmesh.core.gpu import GPUTelemetry
from cloudmesh.core.jobs import JobManager
from cloudmesh.core.features import (
    ping_all, get_uptime, get_top_processes, get_disk_detail,
    get_network_info, get_logged_users, search_files, get_recent_logs,
    snapshot_full_config, restore_full_config,
    encrypt_file, decrypt_file,
    network_speed_test, scan_subnet, cleanup_old, generate_report,
    create_alias, get_aliases, remove_alias, get_version,
)
from cloudmesh.core.panic import PanicManager, TripwireManager, ShamirPanicManager
from cloudmesh.core.weather import WeatherForecast
from cloudmesh.core.gossip import GossipManager
from cloudmesh.core.checkpoint import CheckpointManager
from cloudmesh.core import git_support
from cloudmesh.core.advanced import (
    discover_network, run_full_benchmark, ScheduleManager, NotifyManager,
    CloudMeshAPI, ProfileManager, audit_server, quick_ssh,
    TemplateManager, generate_network_map, load_api_key_file,
)

console = Console()

# Errors go to stderr as well as the console: stdout stays parseable for the
# `--json` callers, and a caller can tell a failed command from a successful one
# by looking at the streams rather than by matching prose.
error_console = Console(stderr=True)


def _error(renderable):
    """Report a failure on stderr, and on the console for interactive use."""
    error_console.print(renderable)

_INITIAL_NODE_KEYS_FILE = resolve_base_dir() / ".node_keys.json"
NODE_KEYS_FILE = _INITIAL_NODE_KEYS_FILE


def _node_keys_file():
    if NODE_KEYS_FILE != _INITIAL_NODE_KEYS_FILE:
        return Path(NODE_KEYS_FILE)
    return resolve_base_dir() / ".node_keys.json"


COMPLETION_COMMANDS = (
    "server metrics monitor dashboard run plan transfer sync history deploy alerts group "
    "service compare cmdlog slice queue relay autosync interactive backup ping uptime top "
    "disk network who find logs export import encrypt decrypt speed scan cleanup report "
    "alias version doctor update status discover bench schedule notify api panic tripwire "
    "weather trust profile audit ssh template map docker firewall ssl logagg reshistory "
    "plugins acl webhooks watcher tunnel database migrate storage drift diagnose node exec watch keys config completions "
    "tw triw test wait"
).split()

COMPLETION_SUBCOMMANDS = {
    "server": ("add", "remove", "list", "status", "test", "info"),
    "group": ("list", "create", "delete", "add", "remove", "run"),
    "service": ("start", "stop", "status", "logs"),
    "node": ("add", "remove", "list", "test", "info", "monitor", "exec",
             "install", "dashboard", "gpu", "job", "relay", "drain", "undrain",
             "rotate-key"),
    "node job": ("start", "status", "list", "kill", "checkpoint", "recover", "checkpoints"),
    "node relay": ("enable", "import", "disable", "status"),
    "relay": ("init", "add", "serve", "status", "revoke"),
    "queue": ("submit", "status", "list", "cancel", "worker"),
    "keys": ("generate", "list", "show", "deploy", "remove-managed"),
    "config": ("list", "export", "import", "show"),
    "completions": ("bash", "zsh", "powershell"),
    "schedule": ("add", "remove", "list", "toggle"),
    "notify": ("setup-telegram", "setup-discord", "send", "status"),
    "panic": ("setup", "execute", "shares", "rotate", "retry-pending"),
    "tripwire": ("plant", "list", "remove", "check"),
    "tw": ("plant", "list", "remove", "check"),
    "triw": ("plant", "list", "remove", "check"),
    "profile": ("list", "save", "load", "delete"),
    "template": ("add", "list", "run", "remove"),
    "docker": ("list-servers", "containers", "compose", "stats", "images",
               "pull", "exec", "logs", "cleanup", "prune"),
    "firewall": ("list-rules", "add-rule", "remove-rule", "status",
                 "check-port", "backup", "load"),
    "ssl": ("check", "check-all", "domains", "add", "remove", "history", "renew-check"),
    "logagg": ("add-source", "sources", "search", "filter", "subscribe", "stats", "clear"),
    "reshistory": ("snapshot", "show", "summary", "clear", "auto"),
    "reshistory auto": ("start", "stop", "status"),
    "plugins": ("list", "add", "remove", "run", "import", "export"),
    "webhooks": ("list", "add", "remove", "test", "log", "send", "enable-all", "disable-all"),
    "watcher": ("list", "add", "remove", "check", "check-status", "alerts"),
    "tunnel": ("list", "add", "remove", "start", "stop", "stop-all", "status", "quick"),
    "database": ("list", "status", "query", "backup"),
    "migrate": (),
    "storage": ("backup", "list", "restore"),
    "drift": ("snapshot", "check", "list", "clear"),
    "diagnose": (),
    "acl": ("users", "add-user", "remove-user", "set-role", "enable", "disable",
            "roles", "add-role", "remove-role"),
}

COMPLETION_OPTIONS = {
    "": ("--help", "-h", "--version", "-V"),
    "test": ("--name", "-n", "--suite", "--coverage", "--help", "-h"),
    "metrics": ("--name", "-n", "--local", "-l", "--json", "-j"),
    "monitor": ("--name", "-n", "--local", "-l", "--json", "-j"),
    "ping": ("--no-nodes", "--json", "-j"),
    "disk": ("--name", "-n", "--json", "-j"),
    "wait": ("--name", "-n", "--local", "-l", "--cpu-below", "--ram-below",
             "--disk-below", "--timeout", "--interval"),
    "dashboard": ("--live", "-l", "--interval", "-i"),
    "watch": ("--interval", "-i"),
    "run": ("--best", "-b", "--servers", "-s", "--max-workers",
            "--timeout", "--json", "-j", "--allow-failures"),
    "group run": ("--group", "-g", "--max-workers", "--timeout", "--json",
                  "-j", "--allow-failures"),
    "exec": ("--name", "-n", "--nodes", "--all", "--json", "-j"),
    "backup": ("--restore",),
    "server add": ("--name", "-n", "--host", "-H", "--user", "-u",
                   "--port", "-p", "--key", "-k", "--password"),
    "server remove": ("--name", "-n"),
    "server test": ("--name", "-n"),
    "server status": ("--name", "-n", "--json", "-j"),
    "server info": ("--name", "-n"),
    "queue submit": ("--timeout", "-t", "--priority", "-p", "--min-cpu-free",
                     "--min-ram-free", "--min-disk-free", "--cpu-claim",
                     "--ram-claim", "--disk-claim", "--idempotent",
                     "--state-dir", "--help", "-h"),
    "queue list": ("--refresh", "--state-dir", "--help", "-h"),
    "queue worker": ("--interval", "-i", "--once", "--state-dir", "--help", "-h"),
    "queue status": ("--state-dir", "--help", "-h"),
    "queue cancel": ("--state-dir", "--help", "-h"),
    "node add": ("--name", "-n", "--host", "-H", "--port", "-p", "--auth-key", "-k",
                 "--tls", "--ca-file"),
    "node drain": ("--name", "-n", "--reason"),
    "node undrain": ("--name", "-n"),
    "node rotate-key": ("--name", "-n"),
    "doctor": ("--fix",),
    "node job start": ("--name", "-n", "--timeout", "-t"),
    "node job status": ("--name", "-n", "--job-id", "-j"),
    "node job list": ("--name", "-n"),
    "node job kill": ("--name", "-n", "--job-id", "-j"),
    "node job checkpoint": ("--name", "-n", "--job-id", "-j"),
    "node job recover": ("--relaunch", "--target", "-t"),
    "keys generate": ("--name", "-n", "--bits", "-b", "--passphrase", "-p",
                      "--force", "-f"),
    "keys deploy": ("--server", "-s"),
    "keys remove-managed": ("--name", "-n"),
    "config export": ("--output", "-o"),
    "completions": ("--shell", "-s", "--output", "-o"),
    "migrate": ("--dry-run", "--verify", "--base-dir", "--help", "-h"),
    "diagnose": ("--name", "-n", "--json", "--help", "-h"),
    "storage restore": ("--help", "-h"),
    "service start": ("--interval", "-i"),
    "service logs": ("--limit", "-l"),
    "reshistory auto start": ("--interval", "-i"),
}


def cmd_docker(args):
    from cloudmesh.core.docker import DockerManager
    dm = DockerManager()
    if args.action == "list-servers":
        result = dm.list_servers()
    elif args.action == "containers":
        result = dm.list_containers(args.server)
    elif args.action == "compose":
        result = dm.docker_compose(
            args.path, args.server, getattr(args, "compose_action", "up")
        )
    elif args.action == "stats":
        result = dm.container_stats(args.server)
    elif args.action == "images":
        result = dm.list_images(args.server)
    elif args.action == "pull":
        result = dm.pull_image(args.image, args.server)
    elif args.action == "exec":
        result = dm.exec_command(args.container, args.cmd, args.server)
    elif args.action == "logs":
        result = dm.container_logs(args.container, args.server, args.lines)
    elif args.action == "cleanup":
        result = dm.cleanup(args.server)
    elif args.action == "prune":
        result = dm.prune(args.server)
    else:
        console.print("[red]Usage: cm docker <action>[/]")
        return
    console.print(result)


def cmd_firewall(args):
    from cloudmesh.core.firewall import FirewallManager
    fm = FirewallManager()
    if args.action == "list-rules":
        rules = fm.list_rules(args.server if hasattr(args, "server") else None)
        if not rules:
            console.print("[yellow]No rules found[/]")
            return
        table = Table(title="Firewall Rules", box=box.ROUNDED)
        table.add_column("#", style="dim")
        table.add_column("Port", style="cyan")
        table.add_column("Protocol")
        table.add_column("Action", style="green")
        table.add_column("Source")
        for i, r in enumerate(rules, 1):
            table.add_row(str(i), str(r.get("port")), r.get("protocol", "tcp"), r.get("action", "allow"), r.get("source", "*"))
        console.print(table)
    elif args.action == "add-rule":
        result = fm.add_rule(
            args.port,
            args.proto,
            getattr(args, "rule_action", "allow"),
            getattr(args, "server", None),
        )
        console.print(f"[green]{result}[/]")
    elif args.action == "remove-rule":
        result = fm.remove_rule(args.port, args.proto, getattr(args, "server", None))
        console.print(f"[green]{result}[/]")
    elif args.action == "status":
        result = fm.status(getattr(args, "server", None))
        console.print(result)
    elif args.action == "check-port":
        result = fm.check_port(args.port, getattr(args, "server", None))
        console.print(result)
    elif args.action == "backup":
        result = fm.backup(getattr(args, "server", None), args.output)
        console.print(f"[green]{result}[/]")
    elif args.action == "load":
        result = fm.load_rules(args.file, getattr(args, "server", None))
        console.print(f"[green]{result}[/]")
    else:
        console.print("[red]Usage: cm firewall <action>[/]")


def cmd_ssl(args):
    from cloudmesh.core.sslcheck import SSLChecker
    sc = SSLChecker()
    if args.action == "check":
        result = sc.check_domain(args.domain, args.port)
        if isinstance(result, dict):
            table = Table(title=f"SSL: {args.domain}", box=box.ROUNDED)
            table.add_column("Property", style="cyan")
            table.add_column("Value")
            for k, v in result.items():
                table.add_row(k, str(v))
            console.print(table)
        else:
            console.print(result)
    elif args.action == "check-all":
        results = sc.check_all()
        table = Table(title="SSL Check All", box=box.ROUNDED)
        table.add_column("Domain", style="cyan")
        table.add_column("Valid")
        table.add_column("Issuer")
        table.add_column("Expiry")
        table.add_column("Days Left")
        for r in results:
            days = r.get("days_left", "?")
            color = "green" if isinstance(days, int) and days > 30 else "red"
            table.add_row(r.get("domain"), str(r.get("valid")), r.get("issuer", "?"), r.get("expiry", "?"), f"[{color}]{days}[/]")
        console.print(table)
    elif args.action == "domains":
        domains = sc.list_domains()
        if not domains:
            console.print("[yellow]No domains configured[/]")
            return
        for d in domains:
            console.print(f"  - {d}")
    elif args.action == "add":
        result = sc.add_domain(args.domain, args.port)
        console.print(f"[green]{result}[/]")
    elif args.action == "remove":
        result = sc.remove_domain(args.domain)
        console.print(f"[green]{result}[/]")
    elif args.action == "history":
        history = sc.history()
        table = Table(title="SSL History", box=box.ROUNDED)
        table.add_column("Domain", style="cyan")
        table.add_column("Check Time")
        table.add_column("Valid")
        table.add_column("Days Left")
        for h in history[-20:]:
            table.add_row(h.get("domain"), h.get("time"), str(h.get("valid")), str(h.get("days_left")))
        console.print(table)
    elif args.action == "renew-check":
        result = sc.renew_check()
        console.print(result)
    else:
        console.print("[red]Usage: cm ssl <action>[/]")


def cmd_logagg(args):
    from cloudmesh.core.logagg import LogAggregator
    la = LogAggregator()
    if args.action == "add-source":
        result = la.add_source(args.server, args.path, args.tag)
        console.print(f"[green]{result}[/]")
    elif args.action == "sources":
        sources = la.list_sources()
        if not sources:
            console.print("[yellow]No sources configured[/]")
            return
        table = Table(title="Log Sources", box=box.ROUNDED)
        table.add_column("Tag", style="cyan")
        table.add_column("Server")
        table.add_column("Path")
        for s in sources:
            table.add_row(s.get("tag", ""), s.get("server", "local"), s.get("path", ""))
        console.print(table)
    elif args.action == "search":
        results = la.search(args.pattern, args.source, args.since, args.limit)
        if not results:
            console.print("[yellow]No matching logs[/]")
            return
        for r in results:
            console.print(f"[dim]{r.get('time', '')}[/] [{r.get('level', 'info')}]{r.get('message', '')}[/]")
    elif args.action == "filter":
        results = la.filter_logs(args.source, args.level, args.since, args.limit)
        if not results:
            console.print("[yellow]No matching logs[/]")
            return
        for r in results:
            console.print(f"[dim]{r.get('time', '')}[/] [{r.get('level', 'info')}]{r.get('message', '')}[/]")
    elif args.action == "subscribe":
        la.subscribe(args.source, args.filter, args.interval)
    elif args.action == "stats":
        result = la.stats()
        console.print(result)
    elif args.action == "clear":
        result = la.clear(args.source)
        console.print(f"[green]{result}[/]")
    else:
        console.print("[red]Usage: cm logagg <action>[/]")


def cmd_reshistory(args):
    from cloudmesh.core.reshistory import (
        snapshot, show_history, summary, clear_history,
        start_auto, stop_auto, auto_status,
    )
    if args.action == "snapshot":
        result = snapshot()
        console.print(f"[green]{result}[/]")
    elif args.action == "show":
        entries = show_history(args.server, getattr(args, "metric", None), args.limit)
        if isinstance(entries, str):
            console.print(f"[yellow]{entries}[/]")
            return
        table = Table(title=f"History: {args.server}", box=box.ROUNDED)
        table.add_column("Time", style="dim")
        table.add_column("CPU %", style="cyan")
        table.add_column("RAM %", style="green")
        table.add_column("Disk %", style="yellow")
        for e in entries:
            table.add_row(e.get("time", ""), f"{e.get('cpu', 0):.1f}", f"{e.get('ram', 0):.1f}", f"{e.get('disk', 0)}%")
        console.print(table)
    elif args.action == "summary":
        result = summary(args.server)
        if isinstance(result, dict) and "error" in result:
            console.print(f"[yellow]{result['error']}[/]")
            return
        table = Table(title=f"Summary: {args.server}", box=box.ROUNDED)
        table.add_column("Metric", style="cyan")
        table.add_column("Min")
        table.add_column("Max")
        table.add_column("Avg/Latest")
        for m in ["cpu", "ram", "disk"]:
            if m in result:
                d = result[m]
                table.add_row(m.upper(), f"{d.get('min', 0):.1f}", f"{d.get('max', 0):.1f}", f"{d.get('avg', d.get('latest', 0)):.1f}")
        console.print(table)
    elif args.action == "clear":
        result = clear_history(getattr(args, "server", None))
        console.print(f"[green]{result}[/]")
    elif args.action == "auto":
        auto = getattr(args, "auto_action", None)
        if auto == "start":
            interval = getattr(args, "interval", 60) or 60
            result = start_auto(interval)
            console.print(f"[green]{result}[/]")
        elif auto == "stop":
            result = stop_auto()
            console.print(f"[yellow]{result}[/]")
        elif auto == "status":
            status = auto_status()
            if status.get("running"):
                console.print(f"[green]Auto-recording is RUNNING (PID {status['pid']})[/]")
            else:
                console.print("[dim]Auto-recording is stopped[/]")
        else:
            console.print("[red]Usage: cm reshistory auto <start|stop|status>[/]")
    else:
        console.print("[red]Usage: cm reshistory <action>[/]")


def cmd_plugins(args):
    from cloudmesh.core.plugins import list_plugins, add_plugin, remove_plugin, run_plugin, import_plugin, export_plugin
    if args.action == "list":
        plugins = list_plugins()
        if not plugins:
            console.print("[yellow]No plugins installed[/]")
            return
        table = Table(title="Plugins", box=box.ROUNDED)
        table.add_column("Name", style="cyan")
        table.add_column("Description")
        table.add_column("Command")
        table.add_column("Targets")
        for p in plugins:
            table.add_row(p.get("name"), p.get("description", ""), p.get("command", "")[:50], p.get("targets", "all"))
        console.print(table)
    elif args.action == "add":
        try:
            result = add_plugin(args.name, args.command, getattr(args, "desc", ""), getattr(args, "targets", "all"))
            console.print(f"[green]{result}[/]")
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            sys.exit(2)
    elif args.action == "remove":
        result = remove_plugin(args.name)
        console.print(f"[green]{result}[/]")
    elif args.action == "run":
        result = run_plugin(args.name, getattr(args, "server", None))
        if isinstance(result, dict):
            for s, o in result.items():
                console.print(f"[cyan]{s}:[/] {o}")
        else:
            console.print(result)
    elif args.action == "import":
        result = import_plugin(args.file)
        console.print(f"[green]{result}[/]")
    elif args.action == "export":
        try:
            if not hasattr(args, "output") or not args.output:
                safe_base = Path(str(args.name)).name
                args.output = f"{safe_base}_plugin.json"
            result = export_plugin(args.name, args.output)
            console.print(f"[green]{result}[/]")
        except (ValueError, OSError) as exc:
            console.print(f"[red]{exc}[/]")
            sys.exit(1)
    else:
        console.print("[red]Usage: cm plugins <action>[/]")


def cmd_acl(args):
    from cloudmesh.core.acl import list_users, add_user, remove_user, set_role, enable_user, disable_user, list_roles, add_role, remove_role
    if args.action == "users":
        users = list_users()
        if not users:
            console.print("[yellow]No users configured[/]")
            return
        table = Table(title="Users", box=box.ROUNDED)
        table.add_column("Username", style="cyan")
        table.add_column("Role")
        table.add_column("Enabled")
        table.add_column("Created")
        for u in users:
            color = "green" if u.get("enabled") else "red"
            table.add_row(u.get("username"), u.get("role"), f"[{color}]{'Yes' if u.get('enabled') else 'No'}[/]", u.get("created", ""))
        console.print(table)
    elif args.action == "add-user":
        result = add_user(args.username, args.password, args.role)
        console.print(f"[green]{result}[/]")
    elif args.action == "remove-user":
        result = remove_user(args.username)
        console.print(f"[green]{result}[/]")
    elif args.action == "set-role":
        result = set_role(args.username, args.role)
        console.print(f"[green]{result}[/]")
    elif args.action == "enable":
        result = enable_user(args.username)
        console.print(f"[green]{result}[/]")
    elif args.action == "disable":
        result = disable_user(args.username)
        console.print(f"[green]{result}[/]")
    elif args.action == "roles":
        roles = list_roles()
        table = Table(title="Roles", box=box.ROUNDED)
        table.add_column("Role", style="cyan")
        table.add_column("Permissions")
        for role, perms in roles.items():
            table.add_row(role, ", ".join(perms))
        console.print(table)
    elif args.action == "add-role":
        perms = [p.strip() for p in args.perms.split(",")]
        result = add_role(args.name, perms)
        console.print(f"[green]{result}[/]")
    elif args.action == "remove-role":
        result = remove_role(args.name)
        console.print(f"[green]{result}[/]")
    else:
        console.print("[red]Usage: cm acl <action>[/]")


def cmd_webhooks(args):
    from cloudmesh.core.webhooks import list_webhooks, add_webhook, remove_webhook, send_webhook, test_webhook, webhook_log, enable_webhook, disable_webhook
    if args.action == "list":
        whs = list_webhooks()
        if not whs:
            console.print("[yellow]No webhooks configured[/]")
            return
        table = Table(title="Webhooks", box=box.ROUNDED)
        table.add_column("Name", style="cyan")
        table.add_column("Type")
        table.add_column("URL")
        table.add_column("Events")
        table.add_column("Enabled")
        for w in whs:
            color = "green" if w.get("enabled") else "red"
            table.add_row(w.get("name"), w.get("type"), w.get("url", "")[:40], ",".join(w.get("events", [])), f"[{color}]{'Yes' if w.get('enabled') else 'No'}[/]")
        console.print(table)
    elif args.action == "add":
        events = [e.strip() for e in args.events.split(",")]
        result = add_webhook(args.name, args.url, args.type, events)
        console.print(f"[green]{result}[/]")
    elif args.action == "remove":
        result = remove_webhook(args.name)
        console.print(f"[green]{result}[/]")
    elif args.action == "test":
        results = test_webhook(args.name)
        for r in results:
            console.print(f"  {r.get('webhook')}: {r.get('status')}")
    elif args.action == "log":
        logs = webhook_log()
        if not logs:
            console.print("[yellow]No webhook log[/]")
            return
        for l in logs:
            console.print(f"[dim]{l.get('time', '')}[/] {l.get('webhook', '')} [{l.get('event', '')}] {l.get('message', '')}")
    elif args.action == "send":
        results = send_webhook(args.message, args.event)
        for r in results:
            console.print(f"  {r.get('webhook')}: {r.get('status')}")
    elif args.action == "enable-all":
        whs = list_webhooks()
        for w in whs:
            enable_webhook(w["name"])
        console.print(f"[green]Enabled {len(whs)} webhooks[/]")
    elif args.action == "disable-all":
        whs = list_webhooks()
        for w in whs:
            disable_webhook(w["name"])
        console.print(f"[green]Disabled {len(whs)} webhooks[/]")
    else:
        console.print("[red]Usage: cm webhooks <action>[/]")


def cmd_watcher(args):
    from cloudmesh.core.watcher import add_watcher, remove_watcher, list_watchers, check_process, check_all_watchers, watcher_alerts
    if args.action == "list":
        watchers = list_watchers()
        if not watchers:
            console.print("[yellow]No watchers configured[/]")
            return
        table = Table(title="Process Watchers", box=box.ROUNDED)
        table.add_column("Name", style="cyan")
        table.add_column("Process")
        table.add_column("Server")
        table.add_column("Alert On")
        table.add_column("Enabled")
        for w in watchers:
            color = "green" if w.get("enabled") else "red"
            table.add_row(w.get("name"), w.get("process", ""), w.get("server", "all"), w.get("alert_on", "stop"), f"[{color}]{'Yes' if w.get('enabled') else 'No'}[/]")
        console.print(table)
    elif args.action == "add":
        result = add_watcher(args.name, args.process, getattr(args, "server", None), args.alert_on)
        console.print(f"[green]{result}[/]")
    elif args.action == "remove":
        result = remove_watcher(args.name)
        console.print(f"[green]{result}[/]")
    elif args.action == "check":
        results = check_all_watchers()
        table = Table(title="Watcher Status", box=box.ROUNDED)
        table.add_column("Watcher", style="cyan")
        table.add_column("Triggered")
        for r in results:
            color = "red" if r.get("triggered") else "green"
            table.add_row(r.get("watcher", ""), f"[{color}]{'YES' if r.get('triggered') else 'No'}[/]")
        console.print(table)
    elif args.action == "check-status":
        result = check_process(args.server, args.process)
        color = "green" if result.get("running") else "red"
        console.print(f"  {result.get('process')}: [{color}]{'Running' if result.get('running') else 'Stopped'}[/] ({result.get('instances', 0)} instances)")
    elif args.action == "alerts":
        alerts = watcher_alerts()
        if not alerts:
            console.print("[yellow]No alerts[/]")
            return
        for a in alerts:
            console.print(f"[dim]{a.get('time', '')}[/] [red]{a.get('alert', '')}[/]")
    else:
        console.print("[red]Usage: cm watcher <action>[/]")



def cmd_tunnel(args):
    from cloudmesh.core.tunnels import list_tunnels, add_tunnel, remove_tunnel, start_tunnel, stop_tunnel, stop_all_tunnels, tunnel_status, quick_tunnel
    if args.action == "list":
        tunnels = list_tunnels()
        if not tunnels:
            console.print("[yellow]No tunnels configured[/]")
            return
        table = Table(title="SSH Tunnels", box=box.ROUNDED)
        table.add_column("Name", style="cyan")
        table.add_column("Host")
        table.add_column("Local Port")
        table.add_column("Remote")
        table.add_column("Created")
        for t in tunnels:
            table.add_row(t.get("name"), t.get("host", ""), str(t.get("local_port", "")), f"{t.get('remote_host', '')}:{t.get('remote_port', '')}", t.get("created", ""))
        console.print(table)
    elif args.action == "add":
        result = add_tunnel(args.name, args.host, args.user, args.local_port, args.remote_host, args.remote_port, getattr(args, "key", None))
        console.print(f"[green]{result}[/]")
    elif args.action == "remove":
        result = remove_tunnel(args.name)
        console.print(f"[green]{result}[/]")
    elif args.action == "start":
        result = start_tunnel(args.name)
        console.print(f"[green]{result}[/]")
    elif args.action == "stop":
        result = stop_tunnel(args.name)
        console.print(f"[green]{result}[/]")
    elif args.action == "stop-all":
        result = stop_all_tunnels()
        console.print(f"[green]{result}[/]")
    elif args.action == "status":
        status = tunnel_status()
        console.print(f"Total: {status.get('total', 0)} | Active: {len(status.get('active', []))} | Inactive: {len(status.get('inactive', []))}")
        for a in status.get("active", []):
            console.print(f"  [green]ACTIVE[/] {a.get('name')} (started {a.get('started', '')})")
    elif args.action == "quick":
        result = quick_tunnel(args.host, args.user, args.local_port, args.remote_port, getattr(args, "key", None))
        console.print(f"[green]{result}[/]")
    else:
        console.print("[red]Usage: cm tunnel <action>[/]")


def cmd_database(args):
    from cloudmesh.core.database import list_databases, db_status, db_query, db_backup, db_check_all
    kw = {"db_type": getattr(args, "type", "mysql"), "host": getattr(args, "host", "127.0.0.1"), "port": getattr(args, "port", None), "user": getattr(args, "user", "root"), "password": getattr(args, "password", "")}
    if args.action == "list":
        result = list_databases(args.server, **kw)
        console.print(result)
    elif args.action == "status":
        result = db_status(args.server, **kw)
        console.print(result)
    elif args.action == "query":
        result = db_query(args.server, args.sql, **kw)
        console.print(result)
    elif args.action == "backup":
        result = db_backup(args.server, args.database, args.path, **kw)
        console.print(f"[green]{result}[/]")
    else:
        console.print("[red]Usage: cm database <action>[/]")


def cmd_migrate(args):
    """Print migration, preview, or verification results for args.base_dir.

    verify takes precedence over dry_run and may initialize storage.
    Raise SystemExit(1) for a reported failure; uncaught migration,
    verification, and backup errors propagate.
    """
    from cloudmesh.core.migrate import MigrationManager, run_migration
    from pathlib import Path as _Path
    base = _Path(args.base_dir) if getattr(args, "base_dir", None) else None
    if getattr(args, "verify", False):
        result = MigrationManager(base).verify()
        table = Table(title="Migration Verify (JSON vs SQLite)", box=box.ROUNDED)
        table.add_column("Type", style="cyan")
        table.add_column("JSON")
        table.add_column("SQLite")
        table.add_column("Status")
        for c in result["checks"]:
            ok = c["match"]
            table.add_row(c["type"], str(c["json"]), str(c["sqlite"]),
                          "[green]match[/]" if ok else "[red]MISMATCH[/]")
        console.print(table)
        if result["errors"]:
            for e in result["errors"][:10]:
                console.print(f"  [red]-[/] {e}")
        console.print(f"[{'green' if result['ok'] else 'red'}]Verify: {'OK' if result['ok'] else 'FAILED'}[/]")
        if not result["ok"]:
            sys.exit(1)
        return
    dry = bool(getattr(args, "dry_run", False))
    result = run_migration(base_dir=base, dry_run=dry)
    if result.get("dry_run"):
        console.print("[cyan]Dry-run: no data was written.[/]")
    table = Table(title="Migration Results", box=box.ROUNDED)
    table.add_column("Type", style="cyan")
    table.add_column("Count")
    for k, v in result["results"].items():
        table.add_row(k, str(v))
    console.print(table)
    if result["errors"]:
        console.print(f"[red]Errors: {len(result['errors'])}[/]")
        for e in result["errors"][:10]:
            console.print(f"  - {e}")
    if result.get("backup_path"):
        console.print(f"[green]Backup: {result['backup_path']}[/]")
    console.print(f"[{'green' if result['success'] else 'red'}]Success: {result['success']}[/]")
    if not result["success"]:
        sys.exit(1)


def cmd_storage(args):
    action = getattr(args, "action", None)
    if action not in ("backup", "list", "restore"):
        console.print("[red]Usage: cm storage <backup|list|restore>[/]")
        return
    from cloudmesh.core.storage import StorageManager
    sm = StorageManager()
    if action == "backup":
        path = sm.backup_database()
        console.print(f"[green]Backup created: {path}[/]")
    elif action == "list":
        backups = sm.list_backups()
        if not backups:
            console.print("[yellow]No backups found[/]")
            return
        for b in backups:
            console.print(f"  - {b}")
    elif action == "restore":
        ok = sm.restore_backup(args.path)
        if ok:
            console.print(f"[green]Restored from {args.path}[/]")
        else:
            console.print(f"[red]Restore failed: {args.path}[/]")
            sys.exit(1)


def cmd_drift(args):
    """Run args.action (snapshot, check, list, or clear) and print its result.

    snapshot replaces the baseline; clear attempts to remove it. check
    raises SystemExit(1) when drift is reported, but returns normally for
    no baseline or a collection error returned by DriftManager.check().
    Component initialization and snapshot errors propagate.
    """
    from cloudmesh.core.drift import DriftManager
    _, server_mgr, *_ = init_components()
    from cloudmesh.core.storage import StorageManager
    sm = StorageManager(resolve_base_dir())
    dm = DriftManager(server_mgr=server_mgr, storage=sm)
    action = getattr(args, "action", None)
    if action == "snapshot":
        state = dm.snapshot()
        total = sum(len(v) for v in state.values() if isinstance(v, dict))
        console.print(f"[green]Baseline recorded: {total} tracked item(s).[/]")
    elif action == "check":
        result = dm.check()
        if not result.get("has_baseline"):
            console.print("[yellow]No baseline recorded. Run: cm drift snapshot[/]")
            return
        if not result.get("drifted"):
            console.print("[green]No drift: live state matches the baseline.[/]")
            return
        table = Table(title="Configuration Drift", box=box.ROUNDED)
        table.add_column("Collection", style="cyan")
        table.add_column("Change")
        for line in dm.summarize(result["diff"]):
            kind, _, change = line.partition(": ")
            table.add_row(kind, change)
        console.print(table)
        sys.exit(1)
    elif action == "list":
        baseline = dm.get_baseline()
        if not baseline:
            console.print("[yellow]No baseline recorded.[/]")
            return
        table = Table(title="Drift Baseline", box=box.ROUNDED)
        table.add_column("Collection", style="cyan")
        table.add_column("Items")
        for kind in ("servers", "nodes", "groups", "schedules", "templates", "aliases", "alert_rules"):
            items = baseline.get(kind, {})
            names = sorted(items) if isinstance(items, dict) else []
            table.add_row(kind, ", ".join(names[:5]) + ("..." if len(names) > 5 else "") or "-")
        console.print(table)
    elif action == "clear":
        dm.clear()
        console.print("[green]Drift baseline cleared.[/]")
    else:
        console.print("[red]Usage: cm drift <snapshot|check|list|clear>[/]")


def cmd_diagnose(args):
    """Print diagnostic findings and raise SystemExit(2) if any are critical.

    A nonempty args.name limits resource checks to that server and excludes
    local metrics; otherwise check local metrics and all configured servers.
    Other checks remain enabled. args.as_json emits findings in check order;
    table output sorts by severity. Initialization and uncaught diagnostic
    errors propagate.
    """
    from cloudmesh.core.diagnose import DiagnoseEngine
    from cloudmesh.core.storage import StorageManager
    _, server_mgr, monitor, *_ = init_components()
    sm = StorageManager(resolve_base_dir())
    engine = DiagnoseEngine(monitor=monitor, server_mgr=server_mgr, storage=sm,
                            base_dir=resolve_base_dir())
    names = None
    if getattr(args, "name", None):
        names = [args.name]
    findings = engine.diagnose(names=names, include_local=not bool(getattr(args, "name", None)))
    if getattr(args, "as_json", False):
        # Plain print: Rich console may wrap or interpret markup inside JSON.
        print(json.dumps(findings, indent=2))
    else:
        colors = {"info": "cyan", "warning": "yellow", "critical": "red"}
        table = Table(title="CloudMesh Diagnose", box=box.ROUNDED)
        table.add_column("Severity", style="bold")
        table.add_column("Target", style="cyan")
        table.add_column("Finding")
        table.add_column("Suggestion", style="dim")
        order = {"critical": 0, "warning": 1, "info": 2}
        for f in sorted(findings, key=lambda f: order.get(f["severity"], 3)):
            color = colors.get(f["severity"], "white")
            table.add_row(f"[{color}]{f['severity'].upper()}[/]", f["target"],
                          f"{f['title']}\n[dim]{f['detail']}[/]" if f["detail"] else f["title"],
                          f["suggestion"])
        console.print(table)
    if any(f["severity"] == "critical" for f in findings):
        sys.exit(2)


def init_components():
    security = SecurityManager()
    from cloudmesh.core.storage import StorageManager
    storage = StorageManager(security.base_dir)
    server_mgr = ServerManager(security, storage)
    monitor = ResourceMonitor(server_mgr)
    health = ServerHealthStore(security.base_dir)
    scheduler = TaskScheduler(server_mgr, monitor, health_store=health)
    dashboard = Dashboard(scheduler)
    transfer = FileTransfer(server_mgr)
    history = HistoryManager(monitor)
    deployer = PackageDeployer(server_mgr)
    notifier = NotifyManager()
    alert_mgr = AlertManager(monitor, notifier=notifier)
    groups_mgr = GroupsManager(security, storage)
    cmd_log = CommandLog()
    return security, server_mgr, monitor, scheduler, dashboard, transfer, history, deployer, alert_mgr, groups_mgr, cmd_log


def cmd_server_add(args):
    security, server_mgr, *_ = init_components()
    try:
        server_mgr.add_server(
            name=args.name, host=args.host, user=args.user,
            port=args.port, key_path=args.key, password=args.password,
        )
        console.print(f"[green]Server '{args.name}' added successfully.[/]")
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        sys.exit(1)


def cmd_server_remove(args):
    security, server_mgr, _, scheduler, *_ = init_components()
    try:
        storage = getattr(server_mgr, "storage", None)
        if storage is not None and hasattr(storage, "backup_database") and args.name in server_mgr.list_servers():
            try:
                storage.backup_database()
            except Exception:
                pass
        server_mgr.remove_server(args.name)
        if scheduler is not None and getattr(scheduler, "health", None) is not None:
            scheduler.health.remove(args.name)
        console.print(f"[green]Server '{args.name}' removed.[/]")
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        sys.exit(1)


def cmd_server_list(args):
    security, server_mgr, *_ = init_components()
    servers = server_mgr.list_servers()
    if not servers:
        console.print("[dim]No servers configured.[/]")
        return
    table = Table(title="Configured Servers", box=box.ROUNDED)
    table.add_column("Name", style="bold")
    table.add_column("Host")
    table.add_column("User")
    table.add_column("Port")
    table.add_column("Status")
    for name in servers:
        info = server_mgr.get_server_info(name)
        table.add_row(name, info["host"], info["user"], str(info.get("port", 22)), info.get("status", "unknown"))
    console.print(table)


def cmd_server_status(args):
    """Show active load, failure streaks, and circuit state per server."""
    _, _, _, scheduler, *_ = init_components()
    snapshot = scheduler.health.snapshot()
    active = scheduler.active_load()
    srv_mgr = getattr(scheduler, "server_mgr", None)
    configured = set(srv_mgr.list_servers()) if srv_mgr is not None else None
    if args.name:
        if configured is not None and args.name not in configured and active.get(args.name, 0) == 0:
            console.print(f"[red]Server '{args.name}' not found.[/]")
            sys.exit(1)
        names = [args.name]
    elif configured is not None:
        names = sorted(configured | {n for n, count in active.items() if count > 0})
    else:
        names = sorted(set(snapshot) | set(active))
    if not names:
        console.print("[dim]No servers configured.[/]")
        return

    payload = {}
    for name in names:
        entry = dict(snapshot.get(name, {}))
        entry.setdefault("failures", 0)
        entry.setdefault("state", "closed")
        entry.setdefault("last_error", None)
        entry.setdefault("last_latency_ms", None)
        entry["active"] = active.get(name, 0)
        payload[name] = entry

    if getattr(args, "as_json", False):
        _print_json(payload)
        return

    table = Table(title="Server Health & Load", box=box.ROUNDED)
    table.add_column("Name", style="bold")
    table.add_column("Active")
    table.add_column("Failures")
    table.add_column("Circuit")
    table.add_column("Latency")
    table.add_column("Last error")
    for name, entry in payload.items():
        state = entry["state"]
        color = "green" if state == "closed" else "yellow" if state == "half-open" else "red"
        latency = entry["last_latency_ms"]
        table.add_row(
            name,
            str(entry["active"]),
            str(entry["failures"]),
            f"[{color}]{state}[/]",
            f"{latency:.1f} ms" if latency is not None else "-",
            (entry["last_error"] or "-")[:80],
        )
    console.print(table)


def cmd_server_test(args):
    security, server_mgr, *_ = init_components()
    console.print(f"[cyan]Testing connection to '{args.name}'...[/]")
    success, msg = server_mgr.test_connection(args.name)
    if success:
        console.print(f"[green]{msg}[/]")
        os_type = server_mgr.detect_os(args.name)
        console.print(f"[green]Detected OS: {os_type}[/]")
    else:
        console.print(f"[red]{msg}[/]")
        sys.exit(1)


def cmd_test(args):
    if not args.suite:
        if args.coverage:
            console.print("[red]--coverage requires --suite.[/]")
            sys.exit(2)
        if not args.name:
            console.print("[red]Specify --name for a server connection test, or use --suite.[/]")
            sys.exit(2)
        cmd_server_test(args)
        return

    tests_dir = Path(__file__).parent / "tests"
    if not tests_dir.is_dir():
        console.print("[red]Project tests are unavailable; run this from a source checkout.[/]")
        sys.exit(2)

    command = [sys.executable, "-m", "pytest", "tests", "-q", "--tb=short"]
    if args.coverage:
        command.extend([
            # The product code only. `--cov=.` from this directory also picks
            # up `tests/`, which are fully executed by definition and inflated
            # the reported number by fifteen points.
            "--cov=core",
            "--cov=node",
            "--cov=main",
            "--cov-report=term-missing:skip-covered",
            # Measured at 48% when the gate was raised from 25%. Three points
            # of headroom cover the tests that skip on one platform. This is a
            # floor, not a target: it may go up, never down.
            "--cov-fail-under=45",
        ])
    console.print("[cyan]Running the CloudMesh test suite...[/]")
    result = subprocess.run(command, cwd=Path(__file__).parent, check=False)
    if result.returncode == 0:
        console.print("[green bold]CloudMesh test suite passed.[/]")
    else:
        console.print(
            f"[red]CloudMesh test suite failed with exit code {result.returncode}.[/]"
        )
    sys.exit(result.returncode)


def _print_json(payload):
    """Emit machine-readable output without rich's tables or markup parsing.

    `console.print` would try to read `[...]` inside JSON as style markup,
    and a table cannot be parsed by the cron job that asked for this.
    """
    print(json.dumps(payload, indent=2, default=str, sort_keys=True))


def cmd_monitor(args):
    _, server_mgr, monitor, *_ = init_components()
    as_json = getattr(args, "as_json", False)
    if args.local:
        metrics = monitor.get_local_metrics()
        if as_json:
            _print_json({"local": metrics})
            return
        _print_metrics("Local Machine", metrics)
        return
    names = [args.name] if args.name else server_mgr.list_servers()
    if not names:
        if as_json:
            _print_json({})
        else:
            console.print("[dim]No servers configured.[/]")
        return
    payload = _collect_metrics(monitor, names)
    if as_json:
        _print_json(payload)
        return
    for name in names:
        result = payload[name]
        if isinstance(result, dict) and "error" in result:
            console.print(f"[red]Error on {name}: {result['error']}[/]")
        else:
            _print_metrics(name, result)


def _prom_escape_label(value):
    """Escape a Prometheus label value per the text exposition specification."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _prom_number(value):
    """Normalize a metric sample value to a valid Prometheus float token."""
    if value is None or isinstance(value, bool):
        return "NaN"
    if isinstance(value, (int, float)):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "+Inf" if value > 0 else "-Inf"
        return str(value)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return "NaN"
    if math.isnan(parsed):
        return "NaN"
    if math.isinf(parsed):
        return "+Inf" if parsed > 0 else "-Inf"
    return str(parsed)


def _prom_sub_metric(data, section, key):
    if not isinstance(data, dict) or "error" in data:
        return "NaN"
    sub = data.get(section)
    if not isinstance(sub, dict):
        return "NaN"
    return _prom_number(sub.get(key))


def _prom_target_up(data):
    if not isinstance(data, dict) or "error" in data or not data:
        return 0
    core_keys = ("cpu_percent", "ram", "disk")
    if any(k in data for k in core_keys) and all(data.get(k) is None for k in core_keys):
        return 0
    return 1


def _prometheus_exposition(payload):
    """Convert collected metrics into Prometheus text exposition format.

    Each metric family gets a HELP/TYPE header, then one sample per server
    with a properly escaped `server` label. A target that failed to respond or
    returned None fields emits NaN (and `cloudmesh_up 0`) so Prometheus scrapers
    never reject the exposition with a parse error.
    """
    lines = []
    items = list((payload or {}).items())

    def family(name, help_text, values):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        for server, value in values:
            escaped = _prom_escape_label(server)
            lines.append(f'{name}{{server="{escaped}"}} {value}')

    family(
        "cloudmesh_up",
        "Whether the target responded with usable metrics (1 = up, 0 = down).",
        [(name, _prom_target_up(data)) for name, data in items],
    )
    family(
        "cloudmesh_cpu_percent",
        "CPU utilisation percentage per server.",
        [
            (
                name,
                "NaN"
                if not isinstance(data, dict) or "error" in data
                else _prom_number(data.get("cpu_percent")),
            )
            for name, data in items
        ],
    )
    family(
        "cloudmesh_ram_used_gb",
        "RAM used in gigabytes per server.",
        [(name, _prom_sub_metric(data, "ram", "used_gb")) for name, data in items],
    )
    family(
        "cloudmesh_ram_total_gb",
        "Total RAM in gigabytes per server.",
        [(name, _prom_sub_metric(data, "ram", "total_gb")) for name, data in items],
    )
    family(
        "cloudmesh_disk_used_gb",
        "Disk used in gigabytes per server.",
        [(name, _prom_sub_metric(data, "disk", "used_gb")) for name, data in items],
    )
    family(
        "cloudmesh_disk_total_gb",
        "Total disk in gigabytes per server.",
        [(name, _prom_sub_metric(data, "disk", "total_gb")) for name, data in items],
    )
    return "\n".join(lines) + "\n"


def cmd_metrics(args):
    """Export server metrics in Prometheus format or as JSON.

    `cm metrics` is the scrape endpoint for external monitoring systems;
    `cm metrics --json` keeps the existing automation contract. `-n NAME`
    limits the exposition to one server, and `--local` exports local metrics.
    """
    _, server_mgr, monitor, *_ = init_components()
    as_json = getattr(args, "as_json", False)
    if getattr(args, "local", False):
        payload = {"local": monitor.get_local_metrics()}
        if as_json:
            _print_json(payload)
        else:
            print(_prometheus_exposition(payload), end="")
        return
    names = [args.name] if args.name else server_mgr.list_servers()
    if not names:
        if as_json:
            _print_json({})
        else:
            print(_prometheus_exposition({}), end="")
        return
    payload = _collect_metrics(monitor, names)
    if as_json:
        _print_json(payload)
        return
    print(_prometheus_exposition(payload), end="")


def _collect_metrics(monitor, names, max_workers=10):
    """Fetch every target's metrics concurrently, preserving target order.

    A fleet monitor that waits for each server in turn costs the sum of every
    round trip. The same private helper keeps both the JSON and the human
    report in input order while the network work overlaps.
    """
    results = {name: None for name in names}
    workers = max(1, min(max_workers, len(names)))

    def fetch(name):
        try:
            return name, monitor.get_all_metrics(name)
        except Exception as exc:
            return name, {"error": str(exc)}

    if workers == 1:
        for name in names:
            _, results[name] = fetch(name)
        return results

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for name, value in pool.map(fetch, names):
            results[name] = value
    return results


def _print_metrics(name, metrics):
    if metrics is None:
        console.print(f"[red]{name}: Unable to fetch metrics[/]")
        return
    cpu = metrics.get("cpu_percent")
    ram = metrics.get("ram") or {}
    disk = metrics.get("disk") or {}
    lines = []
    lines.append(f"  CPU:  {cpu}%" if cpu is not None else "  CPU:  N/A")
    lines.append(f"  RAM:  {ram.get('used_gb', '?')}/{ram.get('total_gb', '?')} GB ({ram.get('percent', '?')}%)")
    lines.append(f"  Disk: {disk.get('used_gb', '?')}/{disk.get('total_gb', '?')} GB ({disk.get('percent', '?')}%)")
    console.print(Panel("\n".join(lines), title=f"[bold]{name}[/]", border_style="cyan", padding=(1, 2)))


def cmd_wait(args):
    """Block until every target satisfies the given thresholds.

    Exit 0 once the condition holds, 1 on timeout, 2 when there is nothing
    to wait for. The exit codes are the feature: this belongs in front of
    another command in a script, not in front of a human.
    """
    _, server_mgr, monitor, *_ = init_components()
    thresholds = {
        "cpu": args.cpu_below,
        "ram": args.ram_below,
        "disk": args.disk_below,
    }
    if all(limit is None for limit in thresholds.values()):
        console.print(
            "[red]Nothing to wait for: pass --cpu-below, --ram-below or --disk-below.[/]"
        )
        raise SystemExit(2)

    if args.local:
        targets = ["local"]

        def collect(_target):
            return monitor.get_local_metrics()
    else:
        targets = [args.name] if args.name else server_mgr.list_servers()

        def collect(target):
            return monitor.get_all_metrics(target)

    if not targets:
        console.print(
            "[yellow]No servers configured. Use --local to wait on this machine.[/]"
        )
        raise SystemExit(2)

    result = wait_for_conditions(
        collect, targets, thresholds,
        timeout=args.timeout, interval=args.interval,
    )
    if result["satisfied"]:
        conditions = ", ".join(
            f"{name} <= {limit}%" for name, limit in result["conditions"].items()
        )
        console.print(
            f"[green]Condition met[/] for {', '.join(targets)} ({conditions}) "
            f"after {result['attempts']} sample(s) in {result['elapsed_seconds']:.1f}s."
        )
        return

    table = Table(title="Still over the threshold", box=box.ROUNDED)
    table.add_column("Target", style="cyan")
    table.add_column("Condition")
    table.add_column("Observed")
    for target, failed in result["unmet"].items():
        for name, (value, limit) in failed.items():
            observed = "not reported" if value is None else f"{value:.1f}%"
            table.add_row(target, f"{name} <= {limit}%", observed)
    for target, message in result["errors"].items():
        table.add_row(target, "reachable", f"[red]{message}[/]")
    console.print(table)
    raise SystemExit(1)


def cmd_dashboard(args):
    _, _, _, scheduler, dashboard, *_ = init_components()
    if args.live:
        dashboard.render_live(refresh_interval=args.interval)
    else:
        dashboard.render_full()


def _fleet_result_line(name, result):
    """Format one target's result for the human-readable report."""
    if result.get("success"):
        return f"  [green]OK[/] {name}: {(result.get('output') or '')[:100]}"
    detail = (result.get("error") or result.get("output") or "failed")[:200]
    return f"  [red]FAIL[/] {name}: {detail}"


def _run_fleet_command(scheduler, args, server_names, title):
    """Run one command across targets with honest exit codes and output.

    JSON mode collects the full report; otherwise each result is printed as
    soon as it arrives. Any failed target makes the command exit non-zero
    unless `--allow-failures` was passed. No targets is an error, not a
    successful no-op.
    """
    as_json = getattr(args, "as_json", False)
    if not as_json:
        console.print(f"[cyan]{title}[/]")
    if not server_names:
        message = "No servers configured."
        if as_json:
            _print_json({"error": message})
        else:
            console.print(f"[red]{message}[/]")
        sys.exit(1)

    def report(name, result):
        if not as_json:
            console.print(_fleet_result_line(name, result))

    results = scheduler.distribute_command(
        args.command,
        server_names,
        max_workers=getattr(args, "max_workers", 10),
        timeout=getattr(args, "timeout", None),
        on_result=report,
    )
    failures = [name for name, result in results.items() if not result.get("success")]
    if as_json:
        _print_json(results)
    elif failures:
        console.print(f"[red]{len(failures)} of {len(results)} server(s) failed[/]")
    else:
        console.print(f"[green]All {len(results)} server(s) succeeded[/]")
    if failures and not getattr(args, "allow_failures", False):
        sys.exit(1)


def cmd_run(args):
    _, server_mgr, _, scheduler, _, _, _, _, _, _, cmd_log = init_components()
    cmd_log.log("run", args.command)
    if args.best:
        if not getattr(args, "as_json", False):
            console.print("[cyan]Running on best server...[/]")
        timeout = getattr(args, "timeout", None)
        result = (
            scheduler.run_on_best(args.command)
            if timeout is None
            else scheduler.run_on_best(args.command, timeout=timeout)
        )
        if getattr(args, "as_json", False):
            _print_json(result)
        elif result["success"]:
            console.print(f"[green]Success on {result['server']} (weight: {result['weight']}):[/]")
            if result.get("output"):
                console.print(result["output"])
        else:
            console.print(f"[red]Failed on {result.get('server', '?')}: {result.get('error', 'Unknown')}[/]")
        if not result["success"] and not getattr(args, "allow_failures", False):
            sys.exit(1)
        return
    if args.servers:
        server_names = [s.strip() for s in args.servers.split(",") if s.strip()]
        title = f"Distributing to: {', '.join(server_names)}"
    else:
        server_names = server_mgr.list_servers()
        title = "Running on all servers..."
    _run_fleet_command(scheduler, args, server_names, title)


def cmd_plan(args):
    _, _, _, scheduler, *_ = init_components()
    tasks = [f"task_{i+1}" for i in range(max(0, args.tasks))]
    plan = scheduler.get_distribution_plan(tasks)
    if not plan:
        console.print("[dim]No servers available for distribution plan.[/]")
        return
    table = Table(title="Distribution Plan", box=box.ROUNDED)
    table.add_column("Server", style="bold")
    table.add_column("Tasks")
    table.add_column("Proportion")
    table.add_column("Weight")
    for name, data in plan.items():
        table.add_row(name, ", ".join(data["tasks"]), f"{data['proportion']}%", str(data["weight"]))
    console.print(table)


def cmd_transfer(args):
    _, server_mgr, *_ = init_components()
    transfer = FileTransfer(server_mgr)
    try:
        if args.from_server and args.to_server:
            result = transfer.transfer_between(args.from_server, args.to_server, args.remote, args.to)
            console.print(f"[green]{result['message']}[/]")
        elif args.to_server:
            remote = args.remote or os.path.basename(args.file)
            result = transfer.upload(args.to_server, args.file, remote)
            console.print(f"[green]{result['message']}[/]")
        elif args.from_server:
            result = transfer.download(args.from_server, args.remote, args.file)
            console.print(f"[green]{result['message']}[/]")
        else:
            console.print("[red]Specify --to-server, --from-server, or both[/]")
    except Exception as e:
        console.print(f"[red]Transfer failed: {e}[/]")
        sys.exit(1)


def cmd_sync(args):
    _, server_mgr, *_ = init_components()
    sync = DirectorySync(server_mgr)
    try:
        if args.from_server and args.to_server:
            console.print(f"[cyan]Syncing from {args.from_server} to {args.to_server}...[/]")
            results = sync.sync_between(args.from_server, args.to_server, args.remote_from, args.remote_to)
        elif args.to_server:
            console.print(f"[cyan]Syncing {args.local} to {args.to_server}:{args.remote_to}...[/]")
            results = sync.sync_to(args.local, args.to_server, args.remote_to)
        elif args.from_server:
            console.print(f"[cyan]Syncing from {args.from_server} to {args.local}...[/]")
            results = sync.sync_from(args.from_server, args.remote_from, args.local)
        else:
            console.print("[red]Specify --to-server, --from-server, or both[/]")
            return

        synced = sum(1 for r in results if r.get("action") == "synced")
        skipped = sum(1 for r in results if r.get("action") == "skipped")
        errors = sum(1 for r in results if not r.get("success"))
        console.print(f"[green]Synced: {synced} | Skipped: {skipped} | Errors: {errors}[/]")
        for r in results:
            if not r.get("success"):
                console.print(f"  [red]Error: {r.get('file', '?')} - {r.get('message', '?')}[/]")
    except Exception as e:
        console.print(f"[red]Sync failed: {e}[/]")


def cmd_history(args):
    _, server_mgr, monitor, *_ = init_components()
    history = HistoryManager(monitor)
    if args.record:
        history.record_all_servers(server_mgr.list_servers())
        console.print("[green]Snapshot recorded for all servers.[/]")
    elif args.stats:
        stats = history.get_stats(args.stats)
        if stats is None:
            console.print(f"[dim]No history for '{args.stats}'[/]")
            return
        table = Table(title=f"Stats: {args.stats}", box=box.ROUNDED)
        table.add_column("Metric")
        table.add_column("Avg")
        table.add_column("Min")
        table.add_column("Max")
        for m in ["cpu", "ram", "disk"]:
            d = stats[m]
            table.add_row(m.upper(), f"{d['avg']}%", f"{d['min']}%", f"{d['max']}%")
        console.print(table)
    elif args.clear:
        history.clear_history(args.clear if args.clear != "all" else None)
        console.print("[green]History cleared.[/]")
    elif args.name:
        hist = history.get_history(args.name, limit=args.limit)
        if not hist:
            console.print(f"[dim]No history for '{args.name}'[/]")
            return
        table = Table(title=f"History: {args.name}", box=box.ROUNDED)
        table.add_column("Time", style="dim")
        table.add_column("CPU")
        table.add_column("RAM")
        table.add_column("Disk")
        for row in hist:
            table.add_row(row["timestamp"][:19], f"{row['cpu_percent']}%", f"{row['ram_percent']}%", f"{row['disk_percent']}%")
        console.print(table)
    else:
        console.print("[dim]Use --name, --record, --stats, or --clear[/]")


def cmd_deploy(args):
    _, server_mgr, *_ = init_components()
    deployer = PackageDeployer(server_mgr)
    if args.install:
        console.print(f"[cyan]Installing '{args.install}' on all servers...[/]")
        results = deployer.install_on_all(args.install)
        for name, res in results.items():
            icon = "[green]OK[/]" if res.get("success") else "[red]FAIL[/]"
            msg = res.get("message") or res.get("output", "")[:80] or res.get("error", "Unknown")
            console.print(f"  {icon} {name}: {msg}")
    elif args.check:
        for name in server_mgr.list_servers():
            installed = deployer.check_installed(name, args.check)
            status = "[green]Installed[/]" if installed else "[red]Not Installed[/]"
            console.print(f"  {name}: {status}")
    elif args.script:
        servers = server_mgr.list_servers()
        server = args.server or (servers[0] if servers else None)
        if not server:
            console.print("[red]No server specified or configured[/]")
            return
        console.print(f"[cyan]Running script on {server}...[/]")
        result = deployer.run_script(server, args.script)
        if result["success"]:
            console.print(f"[green]{result['output']}[/]")
        else:
            console.print(f"[red]{result['error']}[/]")
    else:
        console.print("[dim]Use --install, --check, or --script[/]")


def cmd_alerts(args):
    _, _, _, _, _, _, _, _, alert_mgr, *_ = init_components()
    if args.add:
        parts = [p.strip() for p in args.add.split(",")]
        if len(parts) < 3:
            console.print("[red]Format: name,metric,threshold[,node][,severity][,cooldown][,operator][/]")
            console.print("[dim]severity: info, warning, critical | cooldown: seconds[/]")
            return
        name, metric = parts[0], parts[1]
        try:
            threshold = float(parts[2])
        except ValueError:
            console.print("[red]Threshold must be a number[/]")
            return
        server = parts[3] if len(parts) > 3 and parts[3] else None
        severity = parts[4] if len(parts) > 4 and parts[4] else "warning"
        cooldown = int(parts[5]) if len(parts) > 5 and parts[5] else None
        operator = parts[6] if len(parts) > 6 and parts[6] else "gt"
        alert_mgr.add_rule(name, metric, threshold, server=server,
                           severity=severity, cooldown=cooldown or 300,
                           operator=operator)
        console.print(f"[green]Alert '{name}' added: {metric} {operator} {threshold}% "
                      f"(severity={severity}, cooldown={cooldown or 300}s)[/]")
    elif args.remove:
        alert_mgr.remove_rule(args.remove)
        console.print(f"[green]Alert '{args.remove}' removed.[/]")
    elif args.list_rules:
        rules = alert_mgr.list_rules()
        if not rules:
            console.print("[dim]No alert rules configured.[/]")
            return
        table = Table(title="Alert Rules", box=box.ROUNDED)
        table.add_column("Name", style="bold")
        table.add_column("Metric")
        table.add_column("Operator")
        table.add_column("Threshold")
        table.add_column("Severity")
        table.add_column("Cooldown")
        table.add_column("Server")
        sev_colors = {"info": "cyan", "warning": "yellow", "critical": "red"}
        for r in rules:
            sev = r.get("severity", "warning")
            table.add_row(r["name"], r["metric"], r.get("operator", "gt"),
                          f"{r['threshold']}%",
                          f"[{sev_colors.get(sev, 'white')}]{sev}[/]",
                          f"{r.get('cooldown', 300)}s",
                          r.get("server") or "all")
        console.print(table)
    elif args.check:
        triggered = alert_mgr.check_alerts()
        if not triggered:
            console.print("[green]No alerts triggered.[/]")
        else:
            for a in triggered:
                sev = a.get("severity", "warning")
                color = {"info": "cyan", "warning": "yellow", "critical": "red"}.get(sev, "white")
                console.print(f"[{color}]ALERT[{sev.upper()}]: {a['rule']} on {a['server']} - "
                              f"{a['metric']}={a['value']}% > {a['threshold']}%[/]")
    elif args.history:
        hist = alert_mgr.get_history(limit=args.limit)
        if not hist:
            console.print("[dim]No alert history.[/]")
            return
        for a in hist[-10:]:
            sev = a.get("severity", "warning")
            color = {"info": "cyan", "warning": "yellow", "critical": "red"}.get(sev, "white")
            console.print(f"  [{a['timestamp'][:19]}] [{color}]{sev.upper()}[/] "
                          f"{a['rule']} on {a['server']}: {a['metric']}={a['value']}%")
    else:
        console.print("[dim]Use --add, --remove, --list-rules, --check, or --history[/]")


def cmd_groups(args):
    _, _, _, _, _, _, _, _, _, groups_mgr, _ = init_components()
    if args.action == "list":
        groups = groups_mgr.list_groups()
        if not groups:
            console.print("[dim]No groups configured.[/]")
            return
        table = Table(title="Groups", box=box.ROUNDED)
        table.add_column("Group", style="bold")
        table.add_column("Devices")
        for g, devs in groups.items():
            table.add_row(g, ", ".join(devs) if devs else "[dim]empty[/]")
        console.print(table)
    elif args.action == "create":
        try:
            groups_mgr.create_group(args.name)
            console.print(f"[green]Group '{args.name}' created.[/]")
        except ValueError as e:
            console.print(f"[red]{e}[/]")
    elif args.action == "delete":
        try:
            groups_mgr.delete_group(args.name)
            console.print(f"[green]Group '{args.name}' deleted.[/]")
        except ValueError as e:
            console.print(f"[red]{e}[/]")
    elif args.action == "add":
        groups_mgr.add_to_group(args.group, args.device)
        console.print(f"[green]Added '{args.device}' to '{args.group}'.[/]")
    elif args.action == "remove":
        groups_mgr.remove_from_group(args.group, args.device)
        console.print(f"[green]Removed '{args.device}' from '{args.group}'.[/]")
    elif args.action == "run":
        _, _, _, scheduler, *_ = init_components()
        devs = groups_mgr.get_group_devices(args.group)
        if not devs:
            message = f"Group '{args.group}' is empty or not found."
            if getattr(args, "as_json", False):
                _print_json({"error": message})
            else:
                console.print(f"[red]{message}[/]")
            sys.exit(1)
        _run_fleet_command(
            scheduler,
            args,
            devs,
            f"Running on group '{args.group}': {', '.join(devs)}",
        )


def cmd_service(args):
    _, server_mgr, monitor, _, _, _, history, _, alert_mgr, *_ = init_components()
    service = ServiceMode(server_mgr, monitor, alert_mgr, history)
    if args.action == "start":
        console.print("[cyan]Starting service...[/]")
        service.start(interval=args.interval)
    elif args.action == "stop":
        service.stop()
    elif args.action == "status":
        service.status()
    elif args.action == "logs":
        service.logs(limit=args.limit)


def cmd_compare(args):
    _, server_mgr, monitor, *_ = init_components()
    names = args.devices.split(",") if args.devices else server_mgr.list_servers()
    if len(names) < 2:
        console.print("[red]Need at least 2 devices to compare.[/]")
        return

    table = Table(title="Device Comparison", box=box.ROUNDED)
    table.add_column("Metric", style="bold")
    for name in names:
        table.add_column(name)

    all_metrics = {}
    for name in names:
        try:
            m = monitor.get_all_metrics(name)
            all_metrics[name] = m
        except Exception:
            all_metrics[name] = None

    cpu_vals = []
    ram_vals = []
    disk_vals = []
    weight_vals = []
    for name in names:
        m = all_metrics[name]
        cpu_raw = (m or {}).get("cpu_percent")
        ram_raw = ((m or {}).get("ram") or {}).get("percent")
        disk_raw = ((m or {}).get("disk") or {}).get("percent")
        cpu = cpu_raw if cpu_raw is not None else "N/A"
        ram = ram_raw if ram_raw is not None else "N/A"
        disk = disk_raw if disk_raw is not None else "N/A"
        weight = monitor.calculate_weight(m)
        cpu_vals.append(f"{cpu}%")
        ram_vals.append(f"{ram}%")
        disk_vals.append(f"{disk}%")
        weight_vals.append(str(weight))

    table.add_row("CPU", *cpu_vals)
    table.add_row("RAM", *ram_vals)
    table.add_row("Disk", *disk_vals)
    table.add_row("Weight", *weight_vals)

    best_name = max(names, key=lambda n: monitor.calculate_weight(all_metrics.get(n)))
    table.add_row("Best", *[("[green]YES[/]" if n == best_name else "") for n in names])

    console.print(table)


def cmd_cmdlog(args):
    _, _, _, _, _, _, _, _, _, _, cmd_log = init_components()
    if args.verify:
        result = cmd_log.verify()
        if result["valid"]:
            console.print(f"[green]{result['message']}[/]")
        else:
            console.print(f"[red bold]{result['message']}[/]")
            if "entry" in result:
                entry = result["entry"]
                console.print(f"  Entry #{result['broken_at']}: {entry.get('command', '?')} at {entry.get('timestamp', '?')}")
        return
    if args.clear:
        cmd_log.clear()
        console.print("[green]Command log cleared.[/]")
    elif args.search:
        entries = cmd_log.search(args.search)
        if not entries:
            console.print(f"[dim]No matches for '{args.search}'[/]")
            return
        table = Table(title=f"Search: {args.search}", box=box.ROUNDED)
        table.add_column("Time", style="dim")
        table.add_column("Command")
        for e in entries[-20:]:
            table.add_row(e["timestamp"][:19], e["command"])
        console.print(table)
    else:
        entries = cmd_log.get_recent(args.limit)
        if not entries:
            console.print("[dim]No command history.[/]")
            return
        table = Table(title="Command History", box=box.ROUNDED)
        table.add_column("Time", style="dim")
        table.add_column("Command")
        for e in entries:
            table.add_row(e["timestamp"][:19], e["command"])
        console.print(table)


def cmd_slice(args):
    _, server_mgr, _, scheduler, *_ = init_components()
    files = [f.strip() for f in args.files.split(",") if f.strip()]
    if not files:
        console.print("[red]No files specified. Use --files file1,file2,file3[/]")
        return
    server_names = [s.strip() for s in args.servers.split(",")] if args.servers else None
    plan = scheduler.slice_files(files, server_names)
    if not plan:
        console.print("[dim]No distribution plan generated.[/]")
        return
    if "unassigned" in plan and isinstance(plan["unassigned"], list):
        console.print(
            "[yellow]No servers available; the files were not distributed.[/]"
        )
        console.print("  " + ", ".join(plan["unassigned"]))
        return
    table = Table(title="File Distribution Plan", box=box.ROUNDED)
    table.add_column("Server", style="bold")
    table.add_column("Files")
    table.add_column("Count")
    table.add_column("Proportion")
    table.add_column("Weight")
    for name, data in plan.items():
        table.add_row(name, ", ".join(data["files"][:3]) + ("..." if len(data["files"]) > 3 else ""), str(data["count"]), f"{data['proportion']}%", str(data["weight"]))
    console.print(table)
    if args.execute:
        console.print("\n[cyan]Executing command on each server...[/]")
        failures = 0
        for name, data in plan.items():
            for f in data["files"]:
                command = args.execute.replace("{file}", f)
                try:
                    result = server_mgr.execute(name, command)
                except Exception as exc:
                    failures += 1
                    console.print(f"  [red]FAIL[/] {name}: {command} ({exc})")
                    continue
                if result.get("exit_code") == 0:
                    console.print(f"  [green]OK[/] {name}: {command}")
                else:
                    failures += 1
                    detail = (
                        result.get("stderr") or result.get("stdout") or ""
                    ).strip()
                    console.print(f"  [red]FAIL[/] {name}: {command} ({detail})")
        if failures:
            console.print(f"[red]{failures} command(s) failed[/]")
            sys.exit(1)


def cmd_autosync(args):
    _, server_mgr, *_ = init_components()
    from cloudmesh.core.sync import DirectorySync
    sync = DirectorySync(server_mgr)
    if not args.local or not args.to_server:
        console.print("[red]Specify --local and --to-server[/]")
        return
    console.print(f"[cyan]Auto-syncing {args.local} to {args.to_server}...[/]")
    try:
        results = sync.sync_to(args.local, args.to_server, args.remote_to or args.local)
        synced = sum(1 for r in results if r.get("action") == "synced")
        skipped = sum(1 for r in results if r.get("action") == "skipped")
        errors = sum(1 for r in results if not r.get("success"))
        console.print(f"[green]Synced: {synced} | Skipped: {skipped} | Errors: {errors}[/]")
    except Exception as e:
        console.print(f"[red]Auto-sync failed: {e}[/]")


def cmd_interactive(args):
    _, server_mgr, monitor, scheduler, _, _, _, _, _, groups_mgr, cmd_log = init_components()
    from cloudmesh.core.tui import InteractiveTUI
    tui = InteractiveTUI(server_mgr, monitor, scheduler, groups_mgr, cmd_log)
    tui.run()


def cmd_backup(args):
    security, server_mgr, *_ = init_components()
    storage = getattr(server_mgr, "storage", None)
    if args.restore:
        target = str(args.restore)
        if target.lower().endswith(".db") and storage is not None:
            cand = Path(target)
            if not cand.is_absolute() and not cand.exists():
                cand = storage.backups_dir / cand
            if storage.restore_backup(str(cand)):
                console.print(f"[green]Restored from {args.restore}[/]")
                return
            console.print(f"[red]Restore failed: {args.restore}[/]")
            sys.exit(1)
        try:
            security.restore_backup(args.restore)
            restored_cfg = security.load_config()
            if "servers" in restored_cfg or "groups" in restored_cfg:
                restore_full_config(security, restored_cfg, storage=storage)
            console.print(f"[green]Restored from {args.restore}[/]")
        except Exception as e:
            console.print(f"[red]Restore failed: {e}[/]")
            sys.exit(1)
    else:
        db_backups = []
        if storage is not None and hasattr(storage, "list_backups"):
            db_backups = [Path(p) for p in storage.list_backups()]
        cfg_backups = list(security.list_backups())
        backups = db_backups + cfg_backups
        if not backups:
            console.print("[dim]No backups found.[/]")
            return
        table = Table(title="Available Backups", box=box.ROUNDED)
        table.add_column("File", style="bold")
        table.add_column("Type")
        for b in backups:
            kind = "SQLite DB" if b.suffix == ".db" else "Config"
            table.add_row(str(b.name), kind)
        console.print(table)


def cmd_node_gpu(args):
    keys = _load_node_keys()
    names = [args.name] if args.name else list(keys.keys())
    if not names:
        console.print("[dim]No nodes configured.[/]")
        return
    table = Table(title="GPU Status", box=box.ROUNDED)
    table.add_column("Node", style="bold")
    table.add_column("GPU")
    table.add_column("Usage")
    table.add_column("VRAM")
    table.add_column("Temp")
    for name in names:
        if name not in keys:
            continue
        info = keys[name]
        client = NodeClient.from_config(info, name=name)
        gpu = client.get_gpu()
        if gpu and gpu.get("available"):
            for g in gpu.get("gpus", []):
                table.add_row(
                    name,
                    g.get("name", "?"),
                    f"{g.get('utilization_gpu', '?')}%",
                    f"{g.get('memory_used_mb', '?')}/{g.get('memory_total_mb', '?')} MB",
                    f"{g.get('temperature_gpu', '?')}°C",
                )
        else:
            table.add_row(name, "[dim]No GPU[/]", "-", "-", "-")
    console.print(table)


def _node_error(result):
    """Render a node transport result as one readable line.

    Every `NodeClient` method returns a `{"type": "error", "message": ...}`
    dict when the transport fails, and the job handlers used to print that dict
    at the user verbatim.
    """
    if isinstance(result, dict):
        message = result.get("message") or result.get("error")
        if message:
            return str(message)
        return str(result)
    if result is None:
        return "no response from the node"
    return str(result)


def cmd_node_job(args):
    """Dispatch a node job subcommand by args.job_action.

    Covers start, status, list and kill directly, and routes checkpoint,
    recover and checkpoints to their own handlers. Prints usage and raises
    SystemExit(2) when no subcommand was given.
    """
    keys = _load_node_keys()
    # `node_sub` claims args.action ("job"); every real subcommand lands in
    # job_action. Falling back to args.action here would match nothing and exit
    # 0 in silence.
    action = getattr(args, "job_action", None)
    if action is None:
        console.print("[red]Usage: cm node job <start|status|list|kill|checkpoint|recover|checkpoints>[/]")
        sys.exit(2)

    # These three used to be reached through the node dispatch table, which
    # still lists them; they now arrive as job_action instead.
    if action == "checkpoint":
        return cmd_job_checkpoint(args)
    if action == "recover":
        return cmd_job_recover(args)
    if action == "checkpoints":
        return cmd_job_checkpoints(args)

    if action == "start":
        if args.name not in keys:
            _error(f"Node '{args.name}' not found.")
            return
        info = keys[args.name]
        client = NodeClient.from_config(info, name=args.name)
        console.print(f"[cyan]Starting job on {args.name}: {args.command}[/]")
        result = client.start_job(args.command, timeout=args.timeout)
        if isinstance(result, dict) and result.get("job_id"):
            console.print(f"[green]Job started: {result['job_id']}[/]")
        else:
            console.print(f"[red]Failed to start job: {_node_error(result)}[/]")
            sys.exit(1)
    elif action == "status":
        if args.name not in keys:
            _error(f"Node '{args.name}' not found.")
            return
        info = keys[args.name]
        client = NodeClient.from_config(info, name=args.name)
        result = client.check_job(args.job_id)
        if isinstance(result, dict) and result.get("status"):
            status = result["status"]
            status_color = "green" if status == "completed" else "red" if status in ("failed", "error") else "yellow"
            console.print(f"Job [bold]{args.job_id}[/]: [{status_color}]{status}[/]")
            console.print(f"  Command: {result.get('command', '?')}")
            console.print(f"  Exit code: {result.get('exit_code', '?')}")
            if result.get("stdout"):
                console.print(f"  stdout: {result['stdout'][:200]}")
            if result.get("stderr"):
                console.print(f"  stderr: {result['stderr'][:200]}")
        elif isinstance(result, dict) and result.get("error") == "Job not found":
            # The node answered: this job genuinely does not exist.
            console.print(f"[red]Job '{args.job_id}' not found on {args.name}.[/]")
            sys.exit(1)
        else:
            console.print(f"[red]Could not read job '{args.job_id}': {_node_error(result)}[/]")
            sys.exit(1)
    elif action == "list":
        if args.name not in keys:
            _error(f"Node '{args.name}' not found.")
            return
        info = keys[args.name]
        client = NodeClient.from_config(info, name=args.name)
        jobs = client.list_jobs()
        if not isinstance(jobs, list):
            console.print(f"[red]Could not list jobs: {_node_error(jobs)}[/]")
            sys.exit(1)
        if not jobs:
            console.print("[dim]No jobs.[/]")
            return
        table = Table(title=f"Jobs on {args.name}", box=box.ROUNDED)
        table.add_column("ID", style="bold")
        table.add_column("Command")
        table.add_column("Status")
        table.add_column("Created")
        for j in jobs:
            status = j.get("status", "?")
            color = "green" if status == "completed" else "red" if status in ("failed", "error") else "yellow"
            table.add_row(j.get("id", "?"), j.get("command", "?")[:40], f"[{color}]{status}[/]", j.get("started_at", "?")[:19])
        console.print(table)
    elif action == "kill":
        if args.name not in keys:
            _error(f"Node '{args.name}' not found.")
            return
        info = keys[args.name]
        client = NodeClient.from_config(info, name=args.name)
        result = client.kill_job(args.job_id)
        if isinstance(result, dict) and result.get("success"):
            console.print(f"[green]{result.get('message', 'Killed')}[/]")
        elif isinstance(result, dict) and result.get("message"):
            console.print(f"[red]{result['message']}[/]")
            sys.exit(1)
        else:
            console.print(f"[red]Failed to kill job '{args.job_id}': {_node_error(result)}[/]")
            sys.exit(1)


def cmd_task_queue(args):
    task_queue = SmartTaskQueue(
        _load_node_keys(),
        queue_dir=getattr(args, "state_dir", None),
        drained_provider=lambda: _drain_registry().names(),
    )
    if args.action == "submit":
        try:
            job = task_queue.submit(
                args.job_command,
                timeout=args.timeout,
                priority=args.priority,
                min_cpu_free_percent=args.min_cpu_free,
                min_ram_free_gb=args.min_ram_free,
                min_disk_free_gb=args.min_disk_free,
                cpu_claim_percent=getattr(args, "cpu_claim", None),
                ram_claim_gb=getattr(args, "ram_claim", None),
                disk_claim_gb=getattr(args, "disk_claim", None),
                idempotent=args.idempotent,
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            sys.exit(2)
        if job["status"] == "queued":
            console.print(
                f"[green]Job {job['id']} added to the queue "
                f"(priority {job['priority']}).[/]"
            )
        else:
            console.print(f"[red]Could not queue job: {job.get('error', 'Unknown error')}[/]")
            sys.exit(2)
    elif args.action == "status":
        job = task_queue.get_job(args.job_id)
        if job is None:
            console.print(f"[red]Queued job '{args.job_id}' not found.[/]")
            sys.exit(1)
        status = job["status"]
        status_color = (
            "green" if status in ("completed", "cancelled")
            else "red" if status == "failed"
            else "yellow"
        )
        console.print(f"Job [bold]{job['id']}[/]: [{status_color}]{status}[/]")
        console.print(f"  Node: {job.get('node') or '?'}")
        if job.get("node_job_id"):
            console.print(f"  Node job ID: {job['node_job_id']}")
        console.print(f"  Command: {job.get('command', '?')}")
        if job.get("exit_code") is not None:
            console.print(f"  Exit code: {job['exit_code']}")
        if job.get("stdout"):
            console.print(f"  stdout: {job['stdout'][:200]}")
        if job.get("stderr"):
            console.print(f"  stderr: {job['stderr'][:200]}")
        if job.get("last_error") or job.get("error"):
            console.print(Text(
                f"  Note: {job.get('last_error') or job.get('error')}",
                style="yellow",
            ))
    elif args.action == "list":
        jobs = task_queue.list_jobs(refresh=args.refresh)
        if not jobs:
            console.print("[dim]No queued jobs.[/]")
            return
        table = Table(title="Smart Task Queue", box=box.ROUNDED)
        table.add_column("ID", style="bold")
        table.add_column("Status")
        table.add_column("Priority")
        table.add_column("Node")
        table.add_column("Requirements")
        table.add_column("Command")
        table.add_column("Created")
        for job in jobs:
            requirements = job.get("requirements", {})
            requirement_text = (
                f"CPU >= {requirements.get('min_cpu_free_percent', 0)}%, "
                f"RAM >= {requirements.get('min_ram_free_gb', 0)} GB, "
                f"Disk >= {requirements.get('min_disk_free_gb', 0)} GB"
            )
            table.add_row(
                Text(job["id"], style="bold"),
                Text(job.get("status", "?")),
                Text(str(job.get("priority", 0))),
                Text(job.get("node") or "-"),
                Text(requirement_text),
                Text(job.get("command", "")[:50]),
                Text(job.get("created_at", "")[:19]),
            )
        console.print(table)
    elif args.action == "worker":
        def report_dispatch(summary):
            if summary["dispatched"]:
                console.print(
                    f"[green]Dispatched {len(summary['dispatched'])} job(s): "
                    f"{', '.join(summary['dispatched'])}[/]"
                )

        if not args.once:
            console.print("[cyan]Queue worker running. Press Ctrl+C to stop.[/]")
        try:
            summary = task_queue.run_worker(
                interval=args.interval,
                once=args.once,
                on_pass=None if args.once else report_dispatch,
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            sys.exit(2)
        except KeyboardInterrupt:
            console.print("\n[yellow]Queue worker stopped.[/]")
            return
        except WorkerAlreadyRunningError as exc:
            console.print(f"[red]{exc}[/]")
            sys.exit(2)
        if args.once:
            console.print(
                f"[green]Queue pass complete: dispatched {len(summary['dispatched'])}, "
                f"queued {summary['queued']}, running {summary['running']}.[/]"
            )
    elif args.action == "cancel":
        result = task_queue.cancel(args.job_id)
        if result is None:
            console.print(f"[red]Queued job '{args.job_id}' not found.[/]")
            sys.exit(1)
        if result["success"]:
            console.print(f"[green]Job {args.job_id} cancelled.[/]")
        else:
            console.print(f"[red]Could not cancel job {args.job_id}: {result['error']}[/]")
            sys.exit(1)


def cmd_node_info(args):
    _, server_mgr, monitor, *_ = init_components()
    name = args.name
    try:
        metrics = monitor.get_all_metrics(name)
        info = server_mgr.get_server_info(name)
        weight = monitor.calculate_weight(metrics)
        lines = []
        lines.append(f"[bold]Name:[/] {name}")
        lines.append(f"[bold]Host:[/] {info['host']}")
        lines.append(f"[bold]User:[/] {info['user']}")
        lines.append(f"[bold]OS:[/] {info.get('os_type', '?')}")
        lines.append(f"[bold]Status:[/] {info.get('status', '?')}")
        lines.append(f"[bold]Weight:[/] {weight}")
        if metrics:
            cpu = metrics.get("cpu_percent")
            ram = metrics.get("ram") or {}
            disk = metrics.get("disk") or {}
            lines.append(f"\n[bold]CPU:[/] {cpu}%")
            lines.append(f"[bold]RAM:[/] {ram.get('used_gb', '?')}/{ram.get('total_gb', '?')} GB ({ram.get('percent', '?')}%)")
            lines.append(f"[bold]Disk:[/] {disk.get('used_gb', '?')}/{disk.get('total_gb', '?')} GB ({disk.get('percent', '?')}%)")
        console.print(Panel("\n".join(lines), title=f"[bold]{name}[/]", border_style="cyan", padding=(1, 2)))
    except Exception as e:
        console.print(f"[red]Error: {e}[/]")


def _get_node_keyring():
    """Open the node keyring using storage beside NODE_KEYS_FILE.

    Construction may import legacy nodes and refresh the JSON mirror;
    initialization errors propagate.
    """
    try:
        from cloudmesh.core.nodekeyring import NodeKeyring
    except ImportError:
        from core.nodekeyring import NodeKeyring
    # Derive the storage base from the JSON location so tests that redirect
    # NODE_KEYS_FILE stay isolated from the real package database.
    key_file = _node_keys_file()
    return NodeKeyring(json_path=key_file, base_dir=key_file.parent)


def _load_node_keys():
    """Load the node keyring, falling back to JSON if keyring access raises.

    Return {} if the fallback file is missing or cannot be decoded.
    """
    key_file = _node_keys_file()
    try:
        return _get_node_keyring().load()
    except Exception:
        if key_file.exists():
            try:
                return json.loads(key_file.read_text())
            except Exception:
                return {}
        return {}


def _save_node_keys(keys):
    """Save through the keyring, using private JSON if keyring access raises.

    Errors from the fallback JSON serialization or file write propagate.
    Storage failures suppressed by the keyring do not trigger the fallback.
    """
    key_file = _node_keys_file()
    try:
        _get_node_keyring().save(keys)
    except Exception:
        save_private_json(key_file, keys)


def _drain_registry():
    return DrainRegistry(resolve_base_dir())


def _relay_verify(name):
    """Ping a node through its freshly written relay sidecar."""

    def verify(_name, _entry):
        info = _load_node_keys().get(name)
        if not info:
            return False
        return NodeClient.from_config(info, name=name).ping()

    return verify


def _add_relay_node(args, keys, relay_url):
    """Register a relay-backed node and roll the keyring entry back on failure."""
    ssh_host = getattr(args, "ssh_host", None) or args.host
    ssh_user = getattr(args, "ssh_user", None)
    if not ssh_host or not ssh_user:
        console.print(
            "[red]Relay mode needs --ssh-host (or --host) and --ssh-user.[/]"
        )
        raise SystemExit(2)
    try:
        relay_host, relay_port = split_relay_url(relay_url)
    except RelayError as exc:
        console.print(f"[red]{exc}[/]")
        raise SystemExit(2) from exc

    keys[args.name] = {
        "host": relay_host,
        "port": relay_port,
        "key": args.auth_key,
    }
    _save_node_keys(keys)
    provisioner = RelayProvisioner(RelayProfileStore(), NodeRelayStore())
    try:
        result = provisioner.enable_ssh(
            args.name,
            relay_url,
            ssh_host=ssh_host,
            ssh_user=ssh_user,
            ssh_key=getattr(args, "ssh_key", None),
            ssh_port=getattr(args, "ssh_port", 22),
            pool=getattr(args, "pool", 4),
            verify=_relay_verify(args.name),
        )
    except RelayError as exc:
        keys.pop(args.name, None)
        _save_node_keys(keys)
        console.print(f"[red]Relay setup failed for '{args.name}': {exc}[/]")
        raise SystemExit(1) from exc

    console.print(f"[green]Node '{args.name}' added through relay {relay_url}.[/]")
    if not result.get("restart_ok", True):
        console.print(f"[yellow]{result.get('restart_command')}[/]")


def cmd_node_add_cloud(args):
    keys = _load_node_keys()
    ca_file = getattr(args, "ca_file", None)
    use_tls = getattr(args, "tls", False)
    relay_url = getattr(args, "relay", None)
    if ca_file and not use_tls:
        console.print("[red]--ca-file requires --tls.[/]")
        sys.exit(2)
    if ca_file:
        ca_file = str(Path(ca_file).expanduser().resolve())
        if not Path(ca_file).is_file():
            console.print(f"[red]CA certificate file not found: {ca_file}[/]")
            sys.exit(2)
    if not args.host and not relay_url:
        console.print(
            "[red]Pass --host for a direct node or --relay for a relayed node.[/]"
        )
        sys.exit(2)
    if relay_url and use_tls:
        console.print(
            "[red]--tls configures a direct node; a relay pins its own TLS.[/]"
        )
        sys.exit(2)
    if relay_url:
        _add_relay_node(args, keys, relay_url)
        return
    node = {"host": args.host, "port": args.port, "key": args.auth_key}
    if use_tls:
        node["tls"] = True
    if ca_file:
        node["ca_file"] = ca_file
    keys[args.name] = node
    _save_node_keys(keys)
    transport = "TLS" if use_tls else "TCP"
    console.print(
        f"[green]Node '{args.name}' added ({args.host}:{args.port}, {transport}).[/]"
    )


def cmd_node_remove(args):
    keys = _load_node_keys()
    if args.name in keys:
        del keys[args.name]
        _save_node_keys(keys)
        console.print(f"[green]Node '{args.name}' removed.[/]")
    else:
        _error(f"Node '{args.name}' not found.")


def cmd_node_list_cloud(args):
    keys = _load_node_keys()
    if not keys:
        console.print("[dim]No nodes configured.[/]")
        return
    drained = _drain_registry().names()
    relay_names = NodeRelayStore().names()
    table = Table(title="Cloud Nodes", box=box.ROUNDED)
    table.add_column("Name", style="bold")
    table.add_column("Host")
    table.add_column("Port")
    table.add_column("Transport")
    table.add_column("Status")
    table.add_column("State")
    for name, info in keys.items():
        client = NodeClient.from_config(info, name=name)
        online = client.ping()
        status = "[green]ONLINE[/]" if online else "[red]OFFLINE[/]"
        state = "[yellow]DRAINED[/]" if name in drained else "[green]ACTIVE[/]"
        transport = "RELAY" if name in relay_names else "DIRECT"
        table.add_row(
            name, info["host"], str(info["port"]), transport, status, state
        )
    console.print(table)


def cmd_node_drain(args):
    """Take a node out of queue scheduling without deleting it.

    Deleting a node was the only way to keep queued work off a machine, and
    it took the auth key and the job history with it. A drained node stays
    addressable for direct commands (`cm node exec`, `cm ssh`); only the
    scheduler routes around it.
    """
    keys = _load_node_keys()
    if args.name not in keys:
        _error(f"Node '{args.name}' not found.")
        raise SystemExit(2)
    reason = getattr(args, "reason", None)
    entry = _drain_registry().drain(args.name, reason=reason)
    suffix = f" ({entry['reason']})" if entry.get("reason") else ""
    console.print(
        f"[yellow]Node '{args.name}' drained{suffix}.[/] "
        "New queue jobs skip it; direct commands still reach it."
    )


def cmd_node_undrain(args):
    keys = _load_node_keys()
    if args.name not in keys:
        _error(f"Node '{args.name}' not found.")
        raise SystemExit(2)
    if _drain_registry().undrain(args.name):
        console.print(f"[green]Node '{args.name}' is schedulable again.[/]")
    else:
        console.print(f"[dim]Node '{args.name}' was not drained.[/]")



def cmd_node_rotate_key(args):
    """Rotate one node's auth key without touching the Fernet key.

    Exits non-zero when the node does not confirm the rotation, because an
    unconfirmed rotation is not a completed one.
    """
    panic = PanicManager()
    try:
        actions = panic.rotate_single_node(args.name)
    except KeyError as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(1)
    for action in actions:
        console.print(action)
    if any("PENDING" in action for action in actions):
        sys.exit(1)


def cmd_node_test(args):
    keys = _load_node_keys()
    if args.name not in keys:
        _error(f"Node '{args.name}' not found.")
        return
    info = keys[args.name]
    client = NodeClient.from_config(info, name=args.name)
    console.print(f"[cyan]Testing node '{args.name}'...[/]")
    if client.ping():
        node_info = client.get_info()
        console.print(f"[green]Node ONLINE[/]")
        if node_info:
            console.print(f"  Node ID: {node_info.get('node_id', 'legacy node')}")
            console.print(f"  Hostname: {node_info.get('hostname', '?')}")
            console.print(f"  Platform: {node_info.get('platform', '?')}")
    else:
        if client.last_error:
            console.print(f"[red]Node OFFLINE: {client.last_error}[/]")
        else:
            console.print(f"[red]Node OFFLINE or unreachable[/]")


def cmd_node_info_cloud(args):
    keys = _load_node_keys()
    if args.name not in keys:
        _error(f"Node '{args.name}' not found.")
        return
    info = keys[args.name]
    client = NodeClient.from_config(info, name=args.name)
    metrics = client.get_metrics()
    node_info = client.get_info()
    lines = []
    lines.append(f"[bold]Name:[/] {args.name}")
    lines.append(f"[bold]Host:[/] {info['host']}:{info['port']}")
    if client.last_error:
        lines.append(f"[bold]Relay:[/] [red]{client.last_error}[/]")
    if node_info:
        lines.append(f"[bold]Node ID:[/] {node_info.get('node_id', 'legacy node')}")
        lines.append(f"[bold]Hostname:[/] {node_info.get('hostname', '?')}")
        lines.append(f"[bold]Platform:[/] {node_info.get('platform', '?')}")
    if metrics:
        cpu = metrics.get("cpu_percent")
        ram = metrics.get("ram") or {}
        disk = metrics.get("disk") or {}
        lines.append(f"\n[bold]CPU:[/] {cpu}%")
        lines.append(f"[bold]RAM:[/] {ram.get('used_gb', '?')}/{ram.get('total_gb', '?')} GB ({ram.get('percent', '?')}%)")
        lines.append(f"[bold]Disk:[/] {disk.get('used_gb', '?')}/{disk.get('total_gb', '?')} GB ({disk.get('percent', '?')}%)")
    console.print(Panel("\n".join(lines), title=f"[bold]{args.name}[/]", border_style="cyan", padding=(1, 2)))


def cmd_node_monitor(args):
    keys = _load_node_keys()
    names = [args.name] if args.name else list(keys.keys())
    if not names:
        console.print("[dim]No nodes configured.[/]")
        return
    table = Table(title="Node Resources", box=box.ROUNDED)
    table.add_column("Node", style="bold")
    table.add_column("CPU")
    table.add_column("RAM")
    table.add_column("Disk")
    table.add_column("Weight")
    for name in names:
        if name not in keys:
            continue
        info = keys[name]
        client = NodeClient.from_config(info, name=name)
        metrics = client.get_metrics()
        if metrics:
            cpu = metrics.get("cpu_percent") or 0
            ram = (metrics.get("ram") or {}).get("percent", 0)
            disk = (metrics.get("disk") or {}).get("percent", 0)
            weight = 0
            cpu_free = 100 - cpu
            ram_free = (metrics.get("ram") or {}).get("free_gb", 0)
            weight = round(cpu_free * 0.5 + min(ram_free * 2, 50) * 0.3, 1)
            table.add_row(name, f"{cpu}%", f"{ram}%", f"{disk}%", str(weight))
        else:
            table.add_row(name, "[red]N/A[/]", "[red]N/A[/]", "[red]N/A[/]", "0")
    console.print(table)


def cmd_node_exec(args):
    keys = _load_node_keys()
    if args.name not in keys:
        _error(f"Node '{args.name}' not found.")
        return
    info = keys[args.name]
    client = NodeClient.from_config(info, name=args.name)
    console.print(f"[cyan]Running on {args.name}: {args.command}[/]")
    result = client.execute(args.command)
    if result.get("success"):
        console.print(f"[green]Success (exit {result.get('exit_code', 0)}):[/]")
        if result.get("stdout"):
            console.print(result["stdout"])
    elif client.last_error:
        console.print(f"[red]Failed: {client.last_error}[/]")
    else:
        console.print(f"[red]Failed: {result.get('stderr', 'Unknown error')}[/]")


def cmd_node_relay(args):
    """Dispatch ``cm node relay`` subcommands."""
    action = getattr(args, "relay_action", None) or "enable"
    try:
        if action == "enable":
            return cmd_node_relay_enable(args)
        if action == "import":
            return cmd_node_relay_import(args)
        if action == "disable":
            return cmd_node_relay_disable(args)
        if action == "status":
            return cmd_node_relay_status(args)
    except RelayError as exc:
        console.print(f"[red]Relay error: {exc}[/]")
        raise SystemExit(1) from exc
    console.print(f"[red]Unknown relay action: {action}[/]")
    raise SystemExit(2)


def cmd_node_relay_enable(args):
    if bool(getattr(args, "local", False)) == bool(args.ssh_user):
        console.print("[red]Pass exactly one of --local or --ssh-user.[/]")
        raise SystemExit(2)
    provisioner = RelayProvisioner(RelayProfileStore(), NodeRelayStore())
    if args.local:
        result = provisioner.enable_local(args.name, args.relay, pool=args.pool)
        console.print(f"[green]Relay config written for '{args.name}'.[/]")
        console.print("  Run on the controller:")
        console.print(f"  {result['import_command']}")
        return result

    ssh_host = args.ssh_host
    if not ssh_host:
        info = _load_node_keys().get(args.name)
        entry = NodeRelayStore().get(args.name)
        if info and not entry:
            ssh_host = info.get("host")
    if not ssh_host:
        console.print(
            "[red]--ssh-host is required (or add the node in direct mode first).[/]"
        )
        raise SystemExit(2)
    result = provisioner.enable_ssh(
        args.name,
        args.relay,
        ssh_host=ssh_host,
        ssh_user=args.ssh_user,
        ssh_key=args.ssh_key,
        ssh_port=args.ssh_port,
        pool=args.pool,
        cert=args.cert,
        key=args.key,
        verify=_relay_verify(args.name),
    )
    console.print(
        f"[green]Relay enabled for '{args.name}' ({result['relay_id']}).[/]"
    )
    if not result.get("restart_ok", True):
        console.print(f"[yellow]{result.get('restart_command')}[/]")
    return result


def cmd_node_relay_import(args):
    provisioner = RelayProvisioner(RelayProfileStore(), NodeRelayStore())
    result = provisioner.import_local(
        args.name,
        args.relay,
        args.relay_id,
        args.token,
        args.node_fingerprint,
        args.relay_fingerprint,
    )
    console.print(f"[green]Relay sidecar saved for '{args.name}'.[/]")
    if not result.get("enrolled", False):
        console.print(
            "[yellow]No relay profile on this controller, so the token was "
            "not enrolled yet.[/]"
        )
        console.print(
            "[yellow]Run 'cm relay add' with the relay admin key, then rerun "
            "this import.[/]"
        )
    return result


def cmd_node_relay_disable(args):
    if bool(getattr(args, "local", False)) == bool(args.ssh_user):
        console.print("[red]Pass exactly one of --local or --ssh-user.[/]")
        raise SystemExit(2)
    provisioner = RelayProvisioner(RelayProfileStore(), NodeRelayStore())
    if args.local:
        result = provisioner.disable_local(args.name, args.relay)
        console.print(f"[green]Relay config removed for '{args.name}'.[/]")
        if result.get("revoke_command"):
            console.print(f"  Revoke the token at the relay: {result['revoke_command']}")
        return result
    if not args.ssh_host:
        console.print("[red]--ssh-host is required with --ssh-user.[/]")
        raise SystemExit(2)
    result = provisioner.disable_ssh(
        args.name,
        args.relay,
        ssh_host=args.ssh_host,
        ssh_user=args.ssh_user,
        ssh_key=args.ssh_key,
        ssh_port=args.ssh_port,
    )
    console.print(f"[green]Relay mode disabled for '{args.name}'.[/]")
    if not result.get("restart_ok", True):
        console.print(f"[yellow]{result.get('restart_command')}[/]")
    return result


def cmd_node_relay_status(args):
    entry = NodeRelayStore().get(args.name)
    if not entry:
        console.print(f"[yellow]Node '{args.name}' is in DIRECT mode.[/]")
        return None
    console.print(f"[bold]Node '{args.name}': RELAY[/]")
    console.print(f"  Relay: {entry.get('url', '?')}")
    console.print(f"  Relay ID: {entry.get('relay_id', '?')}")
    console.print(f"  Node fingerprint: {entry.get('node_fingerprint', '?')}")
    console.print(f"  Pinned relay fingerprint: {entry.get('relay_fingerprint', '?')}")
    return entry


def _run_node_installer(server_mgr, server_name, content, extra_files=None):
    """Upload and run the POSIX installer without a predictable remote path.

    ``node-install.sh`` is ``#!/bin/sh`` because the BSD family has no bash.
    A unique remote name avoids clobbering (or following a symlink planted at)
    ``/tmp/node-install.sh``, and the local copy is removed even when upload or
    execution fails.
    """
    local_tmp = None
    remote_tmp = None
    remote_stage_dir = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="cloudmesh-install-",
            suffix=".sh",
            delete=False,
        ) as installer:
            installer.write(content)
            local_tmp = installer.name

        probe = server_mgr.execute(server_name, "mktemp /tmp/cloudmesh-install.XXXXXX")
        if probe.get("exit_code") == 0:
            candidates = probe.get("stdout", "").strip().splitlines()
            if candidates:
                remote_tmp = candidates[-1]
        if not remote_tmp:
            raise RuntimeError(
                "mktemp failed on the remote host; refusing a predictable temporary path"
            )

        transfer = FileTransfer(server_mgr)
        transfer.upload(server_name, local_tmp, remote_tmp)

        cmd = f"sh {shlex.quote(remote_tmp)}"
        if extra_files:
            stage_probe = server_mgr.execute(
                server_name, "mktemp -d /tmp/cloudmesh-stage.XXXXXX"
            )
            if stage_probe.get("exit_code") == 0:
                lines = stage_probe.get("stdout", "").strip().splitlines()
                if lines:
                    remote_stage_dir = lines[-1]
            if not remote_stage_dir:
                raise RuntimeError(
                    "mktemp -d failed on the remote host; refusing a predictable staging directory"
                )
            server_mgr.execute(
                server_name, f"chmod 700 {shlex.quote(remote_stage_dir)}"
            )
            for remote_name, local_path in extra_files.items():
                transfer.upload(
                    server_name,
                    str(local_path),
                    f"{remote_stage_dir}/{remote_name}",
                )
            cmd = f"{cmd} --source-dir {shlex.quote(remote_stage_dir)}"

        server_mgr.execute(server_name, f"chmod +x {shlex.quote(remote_tmp)}")
        return server_mgr.execute(server_name, cmd)
    finally:
        if local_tmp:
            try:
                os.unlink(local_tmp)
            except OSError:
                pass
        if remote_stage_dir:
            try:
                server_mgr.execute(
                    server_name, f"rm -rf {shlex.quote(remote_stage_dir)}"
                )
            except Exception:
                pass
        if remote_tmp:
            try:
                server_mgr.execute(server_name, f"rm -f {shlex.quote(remote_tmp)}")
            except Exception:
                pass


def cmd_node_install(args):
    console.print(f"[cyan]Installing CloudMesh Node on {args.host}...[/]")
    security = SecurityManager()
    server_mgr = ServerManager(security)
    temp_name = f"_install_{args.host}"
    server_mgr.add_server(temp_name, args.host, args.user, key_path=args.key)
    try:
        console.print("  [dim]Uploading installer...[/]")
        node_dir = Path(__file__).parent / "node"
        node_script = node_dir / "node-install.sh"
        node_agent = node_dir / "cloudmesh_node.py"
        node_relay = node_dir / "cloudmesh_relay.py"
        if not node_script.exists():
            console.print("[red]node-install.sh not found in cloudmesh/node/[/]")
            return
        if not node_agent.exists():
            console.print("[red]cloudmesh_node.py not found in cloudmesh/node/[/]")
            return
        extra_files = {"cloudmesh_node.py": node_agent}
        if node_relay.exists():
            extra_files["cloudmesh_relay.py"] = node_relay
        content = node_script.read_text(encoding="utf-8")
        console.print("  [dim]Running installer...[/]")
        try:
            result = _run_node_installer(
                server_mgr, temp_name, content, extra_files=extra_files
            )
        except Exception as exc:
            console.print(f"[red]Installation failed: {exc}[/]")
            return
        if result["exit_code"] == 0:
            console.print("[green]Node installed successfully![/]")
            console.print(result["stdout"])
        else:
            console.print(f"[red]Installation failed:[/]")
            console.print(result["stderr"])
    finally:
        server_mgr.remove_server(temp_name)


# === 20 NEW FEATURES ===

def cmd_ping(args):
    security, server_mgr, *_ = init_components()
    keys = _load_node_keys() if not args.no_nodes else {}
    results = ping_all(server_mgr, keys)
    if getattr(args, "as_json", False):
        _print_json(results)
        return
    table = Table(title="Ping Results", box=box.ROUNDED)
    table.add_column("Name", style="bold")
    table.add_column("Type")
    table.add_column("Status")
    table.add_column("Message")
    for name, r in results.items():
        icon = "[green]ONLINE[/]" if r["online"] else "[red]OFFLINE[/]"
        table.add_row(name, r["type"], icon, r["msg"])
    console.print(table)


def cmd_uptime(args):
    _, server_mgr, *_ = init_components()
    names = [args.name] if args.name else server_mgr.list_servers()
    for name in names:
        up = get_uptime(server_mgr, name)
        console.print(f"  [bold]{name}:[/] {up}")


def cmd_top(args):
    _, server_mgr, *_ = init_components()
    names = [args.name] if args.name else server_mgr.list_servers()
    for name in names:
        procs = get_top_processes(server_mgr, name, args.limit, args.sort)
        table = Table(title=f"Top Processes: {name}", box=box.ROUNDED)
        table.add_column("PID")
        table.add_column(f"{'CPU' if args.sort == 'cpu' else 'RAM'} %")
        table.add_column("Command")
        for p in procs:
            table.add_row(p["pid"], p["usage"], p["name"][:60])
        console.print(table)


def cmd_disk(args):
    _, server_mgr, *_ = init_components()
    names = [args.name] if args.name else server_mgr.list_servers()
    if getattr(args, "as_json", False):
        payload = {}
        for name in names:
            try:
                payload[name] = get_disk_detail(server_mgr, name)
            except Exception as e:
                payload[name] = {"error": str(e)}
        _print_json(payload)
        return
    for name in names:
        disks = get_disk_detail(server_mgr, name)
        table = Table(title=f"Disk Usage: {name}", box=box.ROUNDED)
        table.add_column("Device")
        table.add_column("Size")
        table.add_column("Used")
        table.add_column("Avail")
        table.add_column("Use%")
        table.add_column("Mount")
        for d in disks:
            table.add_row(d["device"], d["size"], d["used"], d["avail"], d["use%"], d["mount"])
        console.print(table)


def cmd_network(args):
    _, server_mgr, *_ = init_components()
    names = [args.name] if args.name else server_mgr.list_servers()
    for name in names:
        info = get_network_info(server_mgr, name)
        console.print(Panel(info, title=f"[bold]{name}[/]", border_style="cyan"))


def cmd_who(args):
    _, server_mgr, *_ = init_components()
    names = [args.name] if args.name else server_mgr.list_servers()
    for name in names:
        users = get_logged_users(server_mgr, name)
        console.print(Panel(users, title=f"Logged In: {name}", border_style="cyan"))


def cmd_find(args):
    _, server_mgr, *_ = init_components()
    if args.name not in server_mgr.list_servers():
        console.print(f"[red]Server '{args.name}' not found[/]")
        return
    files = search_files(server_mgr, args.name, args.path, args.pattern)
    if files:
        for f in files:
            console.print(f"  {f}")
    else:
        console.print("[dim]No files found[/]")


def cmd_logs(args):
    _, server_mgr, *_ = init_components()
    logs = get_recent_logs(server_mgr, args.name, args.file, args.lines)
    console.print(Panel(logs, title=f"Logs: {args.name}", border_style="cyan"))


def cmd_export(args):
    security, server_mgr, *_ = init_components()
    storage = getattr(server_mgr, "storage", None)
    try:
        out = Path(args.file)
        if not out.parent.exists():
            raise FileNotFoundError(f"Directory does not exist: {out.parent}")
        config = snapshot_full_config(security, storage=storage)
        out.write_text(json.dumps(config, indent=2), encoding="utf-8")
        if os.name != "nt":
            try:
                out.chmod(0o600)
            except OSError:
                pass
        console.print(f"[green]Config exported to {args.file}[/]")
    except (OSError, ValueError) as exc:
        console.print(f"[red]Export failed: {exc}[/]")
        sys.exit(1)


def cmd_import(args):
    security, server_mgr, *_ = init_components()
    storage = getattr(server_mgr, "storage", None)
    try:
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        restore_full_config(security, data, storage=storage)
        console.print(f"[green]Config imported from {args.file}[/]")
    except (OSError, ValueError) as exc:
        console.print(f"[red]Import failed: {exc}[/]")
        sys.exit(1)


def cmd_encrypt(args):
    try:
        key, out = encrypt_file(args.file)
        console.print(f"[green]Encrypted: {out}[/]")
        console.print(f"[yellow]Key: {key.decode()}[/]")
    except Exception as exc:
        console.print(f"[red]Encryption failed: {exc}[/]")
        sys.exit(1)


def cmd_decrypt(args):
    try:
        out = decrypt_file(args.file, args.key.encode())
        console.print(f"[green]Decrypted: {out}[/]")
    except Exception as exc:
        console.print(f"[red]Decryption failed: {exc}[/]")
        sys.exit(1)


def cmd_speed(args):
    _, server_mgr, *_ = init_components()
    names = [args.name] if args.name else server_mgr.list_servers()
    for name in names:
        result = network_speed_test(server_mgr, name, args.target, args.count)
        console.print(f"  [bold]{name}:[/] {result}")


def cmd_scan(args):
    console.print(f"[cyan]Scanning {args.subnet} on port {args.port}...[/]")
    found = scan_subnet(args.subnet, args.port)
    if found:
        for ip in found:
            console.print(f"  [green]{ip}[/] - Node detected!")
    else:
        console.print("[dim]No nodes found[/]")


def cmd_cleanup(args):
    security, *_ = init_components()
    removed = cleanup_old(security, max_age_days=args.days)
    console.print(f"[green]Cleaned up {removed} old files[/]")


def cmd_report(args):
    _, server_mgr, monitor, *_ = init_components()
    keys = _load_node_keys()
    report = generate_report(server_mgr, monitor, keys)
    out = Path(args.file) if args.file else Path("cloudmesh_report.json")
    try:
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]Failed to write report: {exc}[/]")
        sys.exit(1)
    console.print(f"[green]Report saved to {out}[/]")


def cmd_alias(args):
    """Remove, list, or create aliases, in that precedence order, and print results."""
    from cloudmesh.core.storage import StorageManager
    storage = StorageManager(resolve_base_dir())
    if getattr(args, "remove", None):
        if remove_alias(args.remove, storage=storage):
            console.print(f"[green]Alias '{args.remove}' removed[/]")
        else:
            console.print(f"[red]Alias '{args.remove}' not found[/]")
        return
    if not getattr(args, "list", False):
        if getattr(args, "name", None) and getattr(args, "cmd", None):
            create_alias(args.name, args.cmd, storage=storage)
            console.print(f"[green]Alias '{args.name}' -> '{args.cmd}'[/]")
            return
        if getattr(args, "name", None) or getattr(args, "cmd", None):
            console.print("[red]Both --name (-n) and --cmd (-c) are required to create an alias.[/]")
            sys.exit(2)
    aliases = get_aliases(storage=storage)
    if not aliases:
        console.print("[dim]No aliases[/]")
        return
    table = Table(title="Aliases", box=box.ROUNDED)
    table.add_column("Alias", style="bold")
    table.add_column("Command")
    for name, cmd in aliases.items():
        table.add_row(name, cmd)
    console.print(table)


def cmd_version(args):
    v = get_version()
    console.print(Panel(
        f"Version: {v['version']}\nPython: {v['python']}\nPlatform: {v['platform']}",
        title="CloudMesh", border_style="cyan"
    ))


_DOCTOR_WARN = "warn"


def _is_hex64(value):
    """True when ``value`` is exactly 64 lowercase hex characters."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _certificate_row(label, path):
    """Build a doctor row for a configured certificate path.

    An unreadable or expired certificate fails; one expiring within 30 days
    warns so a rotation can happen before the relay refuses connections.
    """
    from datetime import UTC

    try:
        from cryptography import x509

        certificate = x509.load_pem_x509_certificate(Path(path).read_bytes())
        expires = getattr(certificate, "not_valid_after_utc", None)
        if expires is None:
            expires = certificate.not_valid_after.replace(tzinfo=UTC)
    except (OSError, ValueError) as exc:
        return (label, False, f"{path} is unreadable: {exc}")

    seconds = (expires - datetime.now(UTC)).total_seconds()
    if seconds < 0:
        return (label, False, f"{path} expired on {expires.date().isoformat()}")
    days_left = int((seconds + 86399) // 86400)
    if days_left <= 30:
        return (label, _DOCTOR_WARN, f"{path} expires in {days_left} day(s)")
    return (label, True, f"{path} valid for {days_left} day(s)")


def _server_registry_check(security_manager, storage_manager):
    """Return whether the v5 SQLite-only server-registry invariant holds."""
    config = security_manager.load_config()
    legacy = config.get("servers") or {}
    database_servers = {s["name"] for s in storage_manager.list_servers()}
    detail = f"sqlite={len(database_servers)} legacy-json={len(legacy)}"
    if legacy:
        return False, f"legacy JSON server registry still present ({detail})"
    return True, f"SQLite only ({detail})"


def _doctor_repairs(base, data_dir):
    """Apply the repairs `cm doctor --fix` is allowed to make.

    Only problems with an obviously safe remedy are touched: a missing data
    directory, a corrupt JSON state file, and loose key permissions on POSIX.
    A corrupt state file is always copied to `<name>.bak` before it is reset,
    and a healthy file is never rewritten. Returns human-readable actions.
    """
    import shutil
    import stat as stat_module

    actions = []
    if not data_dir.is_dir():
        data_dir.mkdir(parents=True, exist_ok=True)
        actions.append(f"Created data directory {data_dir}")

    repair_roots = list(dict.fromkeys((base, data_dir)))
    for root in repair_roots:
        for name in (".node_keys.json", ".schedule.json"):
            path = root / name
            if not path.exists():
                continue
            try:
                json.loads(path.read_text())
            except Exception:
                backup = path.with_name(path.name + ".bak")
                shutil.copy2(path, backup)
                if name == ".node_keys.json":
                    save_private_json(path, {})
                else:
                    path.write_text("{}")
                actions.append(
                    f"Backed up corrupt {name} to {backup.name} and reset it"
                )

        key = root / ".secret.key"
        if key.exists() and os.name != "nt":
            if stat_module.S_IMODE(key.stat().st_mode) & 0o077:
                key.chmod(0o600)
                actions.append("Tightened .secret.key permissions to 0600")

    return actions


def cmd_doctor(args):
    """Print local source, configuration, storage, and Git/update health checks.

    `args.base_dir`, when set, selects the source and storage-check directory.
    The Data directory row independently reports CLOUDMESH_DIR or the package
    default and fails when that path is not a directory. Resolution and stat
    errors for that row become failed checks.

    Storage checks may initialize database/key files, import nodes, and
    refresh their mirror. Report storage and Git check failures in the table;
    source read and file stat errors outside those checks propagate. Failed
    checks do not set an exit status.
    """
    console.print(Panel("[bold bright_blue]CloudMesh Doctor — Security & Health Check[/]", border_style="bright_blue"))
    checks = []
    base = Path(getattr(args, "base_dir", None) or Path(__file__).parent)
    if getattr(args, "fix", False):
        # resolve_base_dir is already imported at module scope; a second,
        # function-local import would shadow it and break the later checks.
        for action in _doctor_repairs(base, resolve_base_dir()):
            console.print(f"[green]FIX[/] {action}")

    api_src = base / "core" / "advanced.py"
    if api_src.exists():
        # Inspect the loaded class, not its source file: a magic string can
        # appear in a comment or docstring and make a broken check pass.
        try:
            from cloudmesh.core.advanced import CloudMeshAPI

            params = inspect.signature(CloudMeshAPI.__init__).parameters
            api_ok = "api_key" in params
            ddos_ok = "DDoSProtection" in inspect.getsource(CloudMeshAPI.__init__)
        except Exception as e:
            api_ok = False
            ddos_ok = False
            console.print(f"[dim]API introspection failed: {e}[/]")
        bind_ok = '"127.0.0.1"' in api_src.read_text()
        checks.append(("API: token auth", api_ok, "API accepts an auth key"))
        checks.append(("API: localhost binding", bind_ok, "Bound to 127.0.0.1"))
        checks.append(("API: DDoS protection", ddos_ok, "Rate limiting enabled"))
    else:
        checks.append(("API source", False, "advanced.py not found"))

    node_src = base / "node" / "cloudmesh_node.py"
    if node_src.exists():
        ncontent = node_src.read_text()
        auth_ok = "compare_digest" in ncontent
        path_ok = "relative_to" in ncontent and "realpath" in ncontent
        ddos_node = "DDoSProtection" in ncontent or "_StandaloneDDoSProtection" in ncontent
        spa_ok = "spa_mode" in ncontent
        checks.append(("Node: hmac.compare_digest", auth_ok, "Uses timing-safe comparison"))
        checks.append(("Node: path traversal guard", path_ok, "Validates paths with realpath+relative_to"))
        checks.append(("Node: DDoS protection", ddos_node, "Anti-DDoS enabled"))
        checks.append(("Node: SPA support", spa_ok, "Single Packet Authorization"))
    else:
        checks.append(("Node source", False, "cloudmesh_node.py not found"))

    ddos_src = base / "core" / "ddos.py"
    checks.append(("DDoS module", ddos_src.exists(), "core/ddos.py present"))

    # `cm update` shells out to git, and pushing your own work needs it too.
    # Nothing used to report this, so the requirement only surfaced as a raw
    # "[Errno 2] No such file or directory: 'git'" when updating.
    try:
        from cloudmesh.core import git_support

        has_git = git_support.git_available()
        checks.append((
            "Git",
            has_git,
            (git_support.git_version() or "available") if has_git
            else "not found - 'cm update' needs git, or use pip",
        ))
        checks.append((
            "Update path",
            git_support.update_support() != "none",
            f"{git_support.update_support()} ({git_support.installed_version() or 'version unknown'})",
        ))
    except Exception as e:
        checks.append(("Git", False, f"check failed: {e}"))

    # Where the database, key, and config actually live. Every other row in this
    # table is the code inspecting itself, so a user with a wrong CLOUDMESH_DIR
    # sees every check green while their data has quietly moved somewhere they
    # did not choose. This row is the only one that can show them that.
    #
    # Deliberately `resolve_base_dir()` with no argument: `--base-dir` means
    # "where the source tree is" -- it is used above to find core/*.py -- so
    # feeding it here would report a source path as though it were the data
    # directory.
    try:
        from cloudmesh.core import storage as storage_module

        data_dir = storage_module.resolve_base_dir()
        configured = bool(os.environ.get("CLOUDMESH_DIR"))
        checks.append((
            "Data directory",
            data_dir.is_dir(),
            f"{data_dir}" + (
                " (from CLOUDMESH_DIR)" if configured else " (package default)"
            ),
        ))
    except Exception as e:
        checks.append(("Data directory", False, f"check failed: {e}"))

    # A config that exists but cannot be read used to look exactly like a
    # fresh install: no servers, no error. Loading still returns defaults so
    # every command keeps working, which makes this row the only place the
    # damage is visible.
    try:
        from cloudmesh.core.security import config_health

        config_ok, config_detail = config_health()
        checks.append(("Config: readable", config_ok, config_detail))
    except Exception as e:
        checks.append(("Config: readable", False, f"check failed: {e}"))

    ssh_src = base / "core" / "ssh_util.py"
    if ssh_src.exists():
        try:
            from cloudmesh.core import ssh_util

            sc = ssh_util
            # The warning class must actually exist, and build_ssh_cmd must
            # default to strict host key checking.
            warn_cls = getattr(sc, "SSHWarning", None)
            warn_subclass = warn_cls is not None and issubclass(warn_cls, UserWarning)
            sig = inspect.signature(sc.build_ssh_cmd)
            strict_default = sig.parameters["strict"].default is True
            checks.append(("SSH: centralized", warn_subclass, "MITM warning class defined"))
            checks.append(("SSH: strict host keys", strict_default, "StrictHostKeyChecking enabled by default"))
        except Exception as e:
            checks.append(("SSH: centralized", False, f"ssh_util introspection failed: {e}"))
    else:
        checks.append(("SSH: centralized", False, "ssh_util.py not found"))

    fw_src = base / "core" / "firewall.py"
    if fw_src.exists():
        fc = fw_src.read_text()
        checks.append(("Firewall: allowlist", "ALLOWED_RULES" in fc, "Rule validation enabled"))
    else:
        checks.append(("Firewall", False, "firewall.py not found"))

    db_src = base / "core" / "database.py"
    if db_src.exists():
        dc = db_src.read_text()
        checks.append(("Database: temp config", "mktemp" in dc and "/tmp/.cm_" not in dc, "Passwords via mktemp files"))  # nosec B108 -- the literal is the subject of a self-diagnosis grep; no file is created
    else:
        checks.append(("Database", False, "database.py not found"))

    tests_dir = base / "tests"
    has_tests = (tests_dir / "test_security.py").exists()
    checks.append(("Test suite", has_tests, "tests/test_security.py exists"))

    secret_key = base / ".secret.key"
    if secret_key.exists():
        key_size = secret_key.stat().st_size
        checks.append(("Encryption key", key_size > 10, f"Key file present ({key_size} bytes)"))
    else:
        checks.append(("Encryption key", False, ".secret.key missing"))

    node_keys = base / ".node_keys.json"
    if node_keys.exists():
        try:
            nk = json.loads(node_keys.read_text())
            checks.append(("Cloud nodes", len(nk) > 0, f"{len(nk)} node(s) configured"))
        except Exception:
            checks.append(("Cloud nodes", False, "Corrupt .node_keys.json"))
    else:
        checks.append(("Cloud nodes", False, "No nodes configured"))

    # === Relay transport (direct mode stays the default) ===
    profile_data = {}
    try:
        profiles = RelayProfileStore()
        profile_data = profiles.load()
        if profiles.last_error:
            checks.append(("Relay profile", False, profiles.last_error))
        elif not profile_data:
            checks.append((
                "Relay profile",
                _DOCTOR_WARN,
                "No relay profile configured (all nodes direct)",
            ))
        else:
            checks.append((
                "Relay profile",
                True,
                f"{len(profile_data)} relay profile(s)",
            ))
    except Exception as e:
        checks.append(("Relay profile", False, f"check failed: {e}"))

    node_relay_data = {}
    try:
        node_relays = NodeRelayStore()
        node_relay_data = node_relays.load()
        if node_relays.last_error:
            checks.append(("Node relay config", False, node_relays.last_error))
        elif not node_relay_data:
            checks.append((
                "Node relay config",
                _DOCTOR_WARN,
                "No node uses a relay (all nodes direct)",
            ))
        else:
            checks.append((
                "Node relay config",
                True,
                f"{len(node_relay_data)} node(s) via relay",
            ))
    except Exception as e:
        checks.append(("Node relay config", False, f"check failed: {e}"))

    malformed = [
        url
        for url, entry in profile_data.items()
        if not _is_hex64(entry.get("relay_fingerprint"))
    ]
    malformed += [
        name
        for name, entry in node_relay_data.items()
        if not _is_hex64(entry.get("relay_fingerprint"))
    ]
    if malformed:
        checks.append((
            "Relay fingerprint",
            False,
            "malformed: " + ", ".join(sorted(malformed)),
        ))
    elif profile_data or node_relay_data:
        checks.append((
            "Relay fingerprint",
            True,
            "All stored fingerprints are 64 hex characters",
        ))
    else:
        checks.append(("Relay fingerprint", True, "No relay configured (direct mode)"))

    ca_paths = [
        entry["ca_file"]
        for entry in profile_data.values()
        if entry.get("ca_file")
    ]
    if not ca_paths:
        checks.append((
            "Relay certificate",
            True,
            "No relay CA file configured (fingerprint pinning only)",
        ))
    else:
        for path in ca_paths:
            checks.append(_certificate_row("Relay certificate", path))

    try:
        local_cert = resolve_base_dir() / ".cloudmesh-node" / "relay-cert.pem"
        if local_cert.is_file():
            checks.append(_certificate_row("Node certificate", local_cert))
        elif node_relay_data:
            checks.append((
                "Node certificate",
                _DOCTOR_WARN,
                f"No local certificate at {local_cert} (remote node)",
            ))
        else:
            checks.append(("Node certificate", True, "No relay configured (direct mode)"))
    except Exception as e:
        checks.append(("Node certificate", False, f"check failed: {e}"))

    if not profile_data:
        checks.append((
            "Relay reachable",
            True,
            "No relay configured (direct mode)",
        ))
    else:
        for url, entry in profile_data.items():
            try:
                RelayAdminClient(
                    url,
                    entry.get("admin_key"),
                    entry.get("relay_fingerprint"),
                    ca_file=entry.get("ca_file"),
                    timeout=1.0,
                ).ping()
            except RelayError as exc:
                checks.append(("Relay reachable", _DOCTOR_WARN, f"{url}: {exc}"))
            except Exception as exc:
                checks.append(("Relay reachable", False, f"{url}: {exc}"))
            else:
                checks.append(("Relay reachable", True, url))

    sched = base / ".schedule.json"
    if sched.exists():
        try:
            s = json.loads(sched.read_text())
            active = sum(1 for v in s.values() if v.get("enabled"))
            checks.append(("Schedules", True, f"{active} active schedule(s)"))
        except Exception:
            checks.append(("Schedules", False, "Corrupt schedule file"))
    else:
        checks.append(("Schedules", True, "No schedules"))

    # === Storage backend health (SQLite source of truth) ===
    try:
        from cloudmesh.core.storage import StorageManager
        # Storage lives in the configured data directory, not in the source
        # tree named by --base-dir. The two differ whenever CLOUDMESH_DIR is set.
        _storage_dir = resolve_base_dir()
        _sm = StorageManager(_storage_dir)
        _db = _storage_dir / "cloudmesh.db"
        if _db.exists():
            checks.append(("Storage: database", True, "cloudmesh.db present"))
        else:
            checks.append(("Storage: database", False, "cloudmesh.db missing (run cm migrate)"))
        _marker_kinds = ("servers", "groups", "nodes", "alerts", "schedules", "templates", "aliases")
        _markers = [k for k in _marker_kinds if _sm.legacy_imported(k)]
        checks.append(("Storage: legacy import", len(_markers) == len(_marker_kinds),
                       f"{len(_markers)}/{len(_marker_kinds)} types imported"))
        try:
            from cloudmesh.core.security import SecurityManager as _SecurityManager
            _registry_ok, _registry_detail = _server_registry_check(
                _SecurityManager(base_dir=str(_storage_dir)), _sm
            )
            checks.append((
                "Storage: server registry", _registry_ok, _registry_detail
            ))
            # Read the JSON mirror file directly: _load_node_keys() may
            # return SQLite data, which would compare SQLite with itself.
            _mirror_file = _storage_dir / ".node_keys.json"
            try:
                _json_nodes = set(json.loads(_mirror_file.read_text()).keys()) \
                    if _mirror_file.exists() else set()
            except Exception:
                _json_nodes = set()
            _db_nodes = {n["name"] for n in _sm.list_nodes()}
            checks.append(("Storage: nodes mirror", _json_nodes == _db_nodes,
                           f"json={len(_json_nodes)} sqlite={len(_db_nodes)}"))
        except Exception as e:
            checks.append(("Storage: mirrors", False, f"check failed: {e}"))
        _backups = sorted(_sm.backups_dir.glob("cloudmesh_backup_*.db"))
        checks.append(("Storage: backups", True, f"{len(_backups)} sqlite backup(s)"))
    except Exception as e:
        checks.append(("Storage backend", False, f"check failed: {e}"))

    permission_fixes = []
    permission_files = (
        (".secret.key", base / ".secret.key"),
        ("config.json", base / "config.json"),
        (".node_keys.json", base / ".node_keys.json"),
        ("cloudmesh.db", base / "cloudmesh.db"),
        ("data/acl.json", base / "data" / "acl.json"),
    )
    for name, path in permission_files:
        if not path.exists():
            continue
        label = f"Storage: {name} perms"
        try:
            ok = private_mode_ok(path)
            if os.name == "nt":
                detail = f"{name} present"
            else:
                mode = oct(path.stat().st_mode & 0o777)
                detail = f"{name} mode {mode}" + ("" if ok else "; expected 0o600")
            checks.append((label, ok, detail))
            if not ok:
                permission_fixes.append(path)
        except OSError as e:
            checks.append((label, False, f"permission check failed: {e}"))
            permission_fixes.append(path)

    table = Table(box=box.ROUNDED)
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details", style="dim")
    all_ok = True
    for label, ok, detail in checks:
        if ok == _DOCTOR_WARN:
            status = "[yellow]WARN[/]"
        else:
            status = "[green]PASS[/]" if ok else "[red]FAIL[/]"
        table.add_row(label, status, detail)
        if not ok:
            all_ok = False
    console.print(table)
    console.print()
    for path in permission_fixes:
        console.print(f"[dim]Fix: chmod 600 {shlex.quote(str(path))}[/]")
    if all_ok:
        console.print("[green bold]All checks passed![/]")
    else:
        console.print("[yellow]Some checks failed — review above[/]")


def cmd_update_via_pip():
    """Install the newest verified 4.1.x wheel from GitHub Releases.

    The updater downloads the release wheel and its ``SHA256SUMS``, verifies
    the digest, and only then asks pip to install that local file. It never
    passes a bare package name to pip, so the unrelated PyPI ``cloudmesh``
    project can never be installed by mistake. Release and verification
    failures are printed without a traceback.
    """
    console.print(f"[cyan]Installed version: {git_support.installed_version() or 'unknown'}[/]")
    try:
        from cloudmesh.core.releases import ReleaseError, update_from_github
    except ImportError:
        from core.releases import ReleaseError, update_from_github

    try:
        message = update_from_github()
    except ReleaseError as e:
        console.print(f"[red]Update failed: {e}[/]")
        return
    except Exception as e:
        console.print(f"[red]Update failed: {e}[/]")
        return
    console.print(f"[green]{message}[/]")


def cmd_update(args):
    """Update a source checkout from origin/main, or upgrade through pip.

    args.pip selects pip without requiring .git or Git, takes precedence over
    args.git, and skips confirmation. Otherwise require .git, fetch and, when
    behind, prompt before pulling unless args.yes is set, then install
    requirements if present. Without .git, print pip instructions and return.
    In a checkout, missing Git raises SystemExit(1) when args.git is set;
    otherwise print advice and return. Git detection and pip helper errors
    propagate; exceptions during the fetch/pull path are reported without
    setting an exit status.
    """
    import subprocess
    import shutil

    repo_dir = Path(__file__).parent.parent
    # --pip is checked before anything else: for a wheel install there is no
    # .git, so the not-a-checkout return below would otherwise swallow it and
    # `cm update --pip` would never run in the one case where pip is the only
    # updater.
    if getattr(args, "pip", False):
        console.print("[cyan]Updating via pip (--pip)...[/]")
        cmd_update_via_pip()
        return

    if not (repo_dir / ".git").exists():
        console.print("[red]Not a git repository. Cannot self-update from git.[/]")
        console.print("[dim]Install a verified GitHub release: cm update --pip[/]")
        console.print("[dim]Releases: https://github.com/ALI88708/CloudMesh/releases[/]")
        return

    if not git_support.git_available():
        console.print("[red]Git is not installed, so 'cm update' cannot pull.[/]")
        if getattr(args, "git", False):
            console.print("[dim]--git was requested but git is missing. Install it from "
                          "https://git-scm.com/downloads[/]")
            sys.exit(1)
        console.print("[dim]Use pip instead: cm update --pip[/]")
        console.print("[dim]Or install Git, then run 'cm update' again.[/]")
        return

    mode = "git (--git)" if getattr(args, "git", False) else "git"
    console.print(f"[cyan]Checking for updates via {mode}...[/]")
    try:
        result = subprocess.run(
            ["git", "fetch", "origin", "main"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            console.print(f"[red]Fetch failed: {result.stderr.strip()}[/]")
            return

        behind = subprocess.run(
            ["git", "rev-list", "--count", "HEAD..origin/main"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=10
        )
        behind_count = int(behind.stdout.strip()) if behind.returncode == 0 else 0

        if behind_count == 0:
            console.print("[green]Already up to date![/]")
            return

        console.print(f"[yellow]Found {behind_count} new commit(s)[/]")

        if not args.yes:
            from rich.prompt import Confirm
            if not Confirm.ask("Pull and install?", default=True):
                console.print("[dim]Update cancelled[/]")
                return

        console.print("[cyan]Pulling latest changes...[/]")
        pull = subprocess.run(
            ["git", "pull", "origin", "main"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=30
        )
        if pull.returncode != 0:
            console.print(f"[red]Pull failed: {pull.stderr.strip()}[/]")
            return

        console.print("[cyan]Reinstalling dependencies...[/]")
        req = repo_dir / "cloudmesh" / "requirements.txt"
        if req.exists():
            pip = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", str(req), "-q"],
                capture_output=True, text=True, timeout=120
            )
            if pip.returncode != 0:
                console.print(f"[yellow]pip install warning: {pip.stderr.strip()[:200]}[/]")

        new_ver = "unknown"
        try:
            new_ver = get_version().get("version", "unknown")
        except Exception:
            pass
        if new_ver == "unknown":
            try:
                import re
                pyproject = repo_dir / "pyproject.toml"
                if pyproject.exists():
                    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(), re.M)
                    if m:
                        new_ver = m.group(1)
            except Exception:
                pass

        console.print(f"[green bold]Updated to CloudMesh v{new_ver}[/]")
    except subprocess.TimeoutExpired:
        console.print("[red]Network timeout — try again later[/]")
    except Exception as e:
        console.print(f"[red]Update failed: {e}[/]")


def cmd_status(args):
    """Print the online status and resource usage of all configured servers."""
    servers = _load_node_keys()
    if not servers:
        if getattr(args, "as_json", False):
            _print_json({})
        else:
            console.print("[dim]No servers configured. Use `cm server add` to add one.[/]")
        return

    results = {}
    table = Table(title="CloudMesh Status", box=box.ROUNDED)
    table.add_column("Name", style="bold")
    table.add_column("Host")
    table.add_column("Status")
    table.add_column("CPU")
    table.add_column("RAM")
    table.add_column("Disk")

    for name, info in servers.items():
        host = info.get("host", "?")
        entry = {"host": host, "status": "offline", "cpu": None, "ram": None, "disk": None}
        try:
            client = NodeClient.from_config(info, name=name)
            if client.ping():
                m = client.get_metrics()
                if isinstance(m, dict):
                    cpu_val = m.get("cpu_percent", 0) or 0
                    ram_info = m.get("ram")
                    ram_val = (
                        ram_info.get("percent", 0)
                        if isinstance(ram_info, dict)
                        else m.get("ram_percent", 0)
                    ) or 0
                    disk_info = m.get("disk")
                    disk_val = (
                        disk_info.get("percent", 0)
                        if isinstance(disk_info, dict)
                        else m.get("disk_percent", 0)
                    ) or 0
                    cpu = f"{float(cpu_val):.0f}%"
                    ram = f"{float(ram_val):.0f}%"
                    disk = f"{float(disk_val):.0f}%"
                    entry["status"] = "online"
                    entry["cpu"] = cpu_val
                    entry["ram"] = ram_val
                    entry["disk"] = disk_val
                    table.add_row(name, host, "[green]ONLINE[/]", cpu, ram, disk)
                else:
                    entry["status"] = "online"
                    table.add_row(name, host, "[green]ONLINE[/]", "-", "-", "-")
            else:
                entry["status"] = "unreachable"
                table.add_row(name, host, "[red]UNREACHABLE[/]", "-", "-", "-")
        except Exception:
            table.add_row(name, host, "[red]OFFLINE[/]", "-", "-", "-")
        results[name] = entry

    if getattr(args, "as_json", False):
        _print_json(results)
    else:
        console.print(table)
        online = sum(1 for v in results.values() if v["status"] == "online")
        console.print(f"\n[dim]{online}/{len(results)} server(s) online[/]")


def cmd_exec(args):
    keys = _load_node_keys()
    command = args.command
    as_json = getattr(args, "as_json", False)

    if args.all_nodes:
        names = list(keys.keys())
    elif args.nodes:
        names = [n.strip() for n in args.nodes.split(",") if n.strip()]
    elif args.name:
        names = [args.name]
    else:
        if as_json:
            _print_json({"error": "Specify --name, --nodes, or --all"})
            sys.exit(2)
        console.print("[red]Specify --name, --nodes, or --all[/]")
        return

    if not names:
        if as_json:
            _print_json({})
        else:
            console.print("[dim]No nodes configured.[/]")
        return

    if not as_json:
        console.print(f"[cyan]Executing on {len(names)} node(s): {command}[/]")

    results = {}

    def run_on_node(n):
        if n not in keys:
            return n, {"success": False, "error": "Node not found"}
        info = keys[n]
        try:
            client = NodeClient.from_config(info, name=n)
            result = client.execute(command)
            if not isinstance(result, dict):
                return n, {"success": False, "error": str(result)}
            return n, result
        except Exception as exc:
            return n, {"success": False, "error": str(exc)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(names), 10)) as pool:
        futures = {pool.submit(run_on_node, n): n for n in names}
        for future in concurrent.futures.as_completed(futures):
            name, result = future.result()
            results[name] = result

    if as_json:
        _print_json(results)
        return

    table = Table(title="Execution Results", box=box.ROUNDED)
    table.add_column("Node", style="bold")
    table.add_column("Status")
    table.add_column("Exit Code")
    table.add_column("Output")
    for name, res in results.items():
        if res.get("success"):
            table.add_row(name, "[green]OK[/]", str(res.get("exit_code", 0)), (res.get("stdout", "") or "")[:80])
        else:
            err_msg = res.get("error") or res.get("message") or res.get("stderr") or ""
            table.add_row(name, "[red]FAIL[/]", "-", str(err_msg)[:80])
    console.print(table)
    ok = sum(1 for r in results.values() if r.get("success"))
    console.print(f"\n[dim]{ok}/{len(results)} succeeded[/]")


def cmd_watch(args):
    """Continuously refresh and print live metrics for all servers and nodes until interrupted."""
    import subprocess as _sp

    interval = args.interval
    keys = _load_node_keys()
    security, server_mgr, monitor, *_ = init_components()

    console.print(f"[cyan]Watching every {interval}s — Press Ctrl+C to stop[/]\n")

    try:
        while True:
            _sp.run(["cls" if sys.platform == "win32" else "clear"], shell=False)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            console.print(Panel(f"[bold]CloudMesh Watch[/] — {now}", border_style="bright_blue"))

            names_ssh = server_mgr.list_servers()
            names_node = list(keys.keys())

            if names_ssh:
                table = Table(title="SSH Servers", box=box.SIMPLE_HEAVY)
                table.add_column("Name", style="bold", min_width=15)
                table.add_column("CPU", justify="right")
                table.add_column("RAM", justify="right")
                table.add_column("Disk", justify="right")
                table.add_column("Weight", justify="right")
                for name in names_ssh:
                    try:
                        m = monitor.get_all_metrics(name)
                        if m:
                            cpu = m.get("cpu_percent", 0)
                            ram = (m.get("ram") or {}).get("percent", 0)
                            disk = (m.get("disk") or {}).get("percent", 0)
                            w = monitor.calculate_weight(m)
                            cc = "red" if cpu > 80 else "yellow" if cpu > 50 else "green"
                            rc = "red" if ram > 80 else "yellow" if ram > 50 else "green"
                            dc = "red" if disk > 80 else "yellow" if disk > 50 else "green"
                            table.add_row(name, f"[{cc}]{cpu}%[/]", f"[{rc}]{ram}%[/]", f"[{dc}]{disk}%[/]", str(w))
                        else:
                            table.add_row(name, "[red]?[/]", "[red]?[/]", "[red]?[/]", "?")
                    except Exception:
                        table.add_row(name, "[red]ERR[/]", "-", "-", "-")
                console.print(table)
                gpu_table = Table(title="GPU Telemetry (SSH)", box=box.SIMPLE_HEAVY)
                gpu_table.add_column("Name", style="bold", min_width=15)
                gpu_table.add_column("Model", min_width=16)
                gpu_table.add_column("Util", justify="right")
                gpu_table.add_column("Mem Used/Tot", justify="right")
                gpu_table.add_column("Temp", justify="right")
                gpu_shown = False
                for name in names_ssh:
                    try:
                        gpu = monitor.get_gpu(name)
                        if not gpu:
                            continue
                        gpu_shown = True
                        util = gpu.get("utilization_percent")
                        uc = "red" if (util or 0) > 80 else "yellow" if (util or 0) > 50 else "green"
                        temp = gpu.get("temperature_c")
                        tc = "red" if (temp or 0) > 80 else "yellow" if (temp or 0) > 60 else "green"
                        gpu_table.add_row(
                            name,
                            gpu.get("name", "?"),
                            f"[{uc}]{util}%[/]",
                            f"{gpu.get('memory_used_mb')}/{gpu.get('memory_total_mb')} MB",
                            f"[{tc}]{temp}°C[/]",
                        )
                    except Exception:
                        continue
                if gpu_shown:
                    console.print(gpu_table)

            if names_node:
                table = Table(title="Cloud Nodes", box=box.SIMPLE_HEAVY)
                table.add_column("Name", style="bold", min_width=15)
                table.add_column("CPU", justify="right")
                table.add_column("RAM", justify="right")
                table.add_column("Disk", justify="right")
                table.add_column("Status")
                for name in names_node:
                    info = keys[name]
                    try:
                        client = NodeClient.from_config(info, name=name)
                        metrics = client.get_metrics()
                        if metrics:
                            cpu = metrics.get("cpu_percent", 0)
                            ram = (metrics.get("ram") or {}).get("percent", 0)
                            disk = (metrics.get("disk") or {}).get("percent", 0)
                            cc = "red" if cpu > 80 else "yellow" if cpu > 50 else "green"
                            rc = "red" if ram > 80 else "yellow" if ram > 50 else "green"
                            dc = "red" if disk > 80 else "yellow" if disk > 50 else "green"
                            table.add_row(name, f"[{cc}]{cpu}%[/]", f"[{rc}]{ram}%[/]", f"[{dc}]{disk}%[/]", "[green]ON[/]")
                        else:
                            table.add_row(name, "-", "-", "-", "[yellow]?[/]")
                    except Exception:
                        table.add_row(name, "-", "-", "-", "[red]OFF[/]")
                console.print(table)

            total = len(names_ssh) + len(names_node)
            console.print(f"\n[dim]{total} server(s) | Refreshing in {interval}s | Ctrl+C to stop[/]")
            time.sleep(interval)
    except KeyboardInterrupt:
        console.print("\n[dim]Watch stopped[/]")


_SSH_KEY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_RESERVED_SSH_FILENAMES = {
    "authorized_keys",
    "authorized_keys2",
    "known_hosts",
    "known_hosts.old",
    "config",
    "environment",
    "rc",
}


_SECRET_CONFIG_KEYS = frozenset(
    {
        "key",
        "auth_key",
        "admin_key",
        "node_token",
        "password",
        "password_hash",
        "salt",
        "secret",
        "token",
        "bot_token",
        "webhook_url",
        "chat_id",
    }
)

# Suffixes that carry a credential whatever the prefix is (`admin_key`,
# `signing_secret`, `access_token`, ...). Checked alongside the exact set so a
# new provider's field name cannot silently leak through `cm config show`.
_SECRET_CONFIG_SUFFIXES = ("_key", "_secret", "_token", "_password")


def _is_secret_config_key(name, secret_keys):
    lowered = str(name).lower()
    return lowered in secret_keys or lowered.endswith(_SECRET_CONFIG_SUFFIXES)


def _redact_config_preview(value, secret_keys=_SECRET_CONFIG_KEYS):
    """Recursively redact sensitive fields in `cm config show` output.

    Redaction is by key name, so it also catches secrets nested inside
    `.node_keys.json` and `.notify.json`. A caller can widen the set for files
    where an innocuous-looking key carries a credential, e.g. a Slack/Discord
    webhook whose whole URL *is* the secret.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if v and _is_secret_config_key(k, secret_keys):
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact_config_preview(v, secret_keys)
        return out
    if isinstance(value, list):
        return [_redact_config_preview(item, secret_keys) for item in value]
    return value


def cmd_keys(args):
    """Generate, list, show, deploy, or remove managed SSH keys."""
    home = Path.home()
    ssh_dir = home / ".ssh"
    keys_file = resolve_base_dir() / ".ssh_keys.json"

    def load_keys():
        if keys_file.exists():
            try:
                return json.loads(keys_file.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def save_keys(data):
        save_private_json(keys_file, data)

    if args.action == "generate":
        key_name = args.name or "cloudmesh_key"
        if (
            not isinstance(key_name, str)
            or not _SSH_KEY_NAME.fullmatch(key_name)
            or ".." in key_name
            or key_name.lower() in _RESERVED_SSH_FILENAMES
        ):
            console.print(
                "[red]Invalid SSH key name: use only letters, digits, '.', '_' or '-' "
                "(and not reserved SSH filenames).[/]"
            )
            sys.exit(2)
        ssh_dir.mkdir(exist_ok=True)
        if os.name != "nt":
            try:
                ssh_dir.chmod(0o700)
            except OSError:
                pass
        key_path = ssh_dir / key_name
        pub_key_path = Path(f"{key_path}.pub")
        if (key_path.exists() or pub_key_path.exists()) and not args.force:
            console.print(f"[red]Key {key_path} already exists. Use --force to overwrite.[/]")
            return
        if args.force:
            for existing in (key_path, pub_key_path):
                try:
                    existing.unlink()
                except FileNotFoundError:
                    pass
        bits = args.bits or 4096
        console.print(f"[cyan]Generating {bits}-bit SSH key: {key_path}[/]")
        result = subprocess.run(
            ["ssh-keygen", "-t", "ed25519" if bits == 256 else "rsa", "-b", str(bits),
             "-f", str(key_path), "-N", args.passphrase or "", "-C", f"cloudmesh@{key_name}"],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            saved = load_keys()
            saved[key_name] = {"path": str(key_path), "pub": str(key_path) + ".pub", "bits": bits, "created": datetime.now().isoformat()}
            save_keys(saved)
            console.print(f"[green]Key generated: {key_path}[/]")
            console.print(f"[green]Public key: {key_path}.pub[/]")
        else:
            console.print(f"[red]Key generation failed: {result.stderr}[/]")

    elif args.action == "list":
        saved = load_keys()
        ssh_dir = home / ".ssh"
        all_keys = []
        if ssh_dir.exists():
            for f in ssh_dir.iterdir():
                if f.is_file() and f.suffix == "" and not f.name.endswith(".pub") and f.name not in _RESERVED_SSH_FILENAMES:
                    try:
                        result = subprocess.run(
                            ["ssh-keygen", "-l", "-f", str(f)],
                            capture_output=True, text=True, timeout=5
                        )
                        if result.returncode == 0:
                            all_keys.append({"path": str(f), "info": result.stdout.strip()})
                    except Exception:
                        pass
        if saved:
            for name, info in saved.items():
                all_keys.append({"path": info.get("path", "?"), "info": f"(managed: {name}) bits={info.get('bits', '?')}"})

        if not all_keys:
            console.print("[dim]No SSH keys found in ~/.ssh[/]")
            return
        for k in all_keys:
            console.print(Text(f"  {k['path']}: {k['info']}"))
        console.print(f"\n[dim]{len(all_keys)} key(s) found[/]")

    elif args.action == "show":
        pub_path = Path(args.pub_file)
        if not pub_path.is_file():
            console.print(f"[red]File not found: {pub_path}[/]")
            return
        content = pub_path.read_text(encoding="utf-8", errors="replace").strip()
        console.print(Panel(content, title=f"Public Key: {pub_path.name}", border_style="cyan"))

    elif args.action == "deploy":
        _, server_mgr, *_ = init_components()
        pub_path = Path(args.pub_file)
        if not pub_path.is_file():
            console.print(f"[red]Public key not found: {pub_path}[/]")
            return
        pub_content = pub_path.read_text(encoding="utf-8", errors="replace").strip()
        if (
            not pub_content
            or "\n" in pub_content
            or "\r" in pub_content
            or "PRIVATE KEY" in pub_content
            or not pub_content.startswith(("ssh-", "ecdsa-", "sk-"))
        ):
            console.print("[red]Refusing to deploy: file is not a valid single-line OpenSSH public key.[/]")
            sys.exit(2)
        names = [args.server] if args.server else server_mgr.list_servers()
        if not names:
            console.print("[dim]No servers configured[/]")
            return
        quoted_pub = shlex.quote(pub_content)
        remote_cmd = (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys "
            "&& chmod 600 ~/.ssh/authorized_keys "
            f"&& (grep -qxF {quoted_pub} ~/.ssh/authorized_keys 2>/dev/null "
            f"|| printf '%s\\n' {quoted_pub} >> ~/.ssh/authorized_keys)"
        )
        console.print(f"[cyan]Deploying key to {len(names)} server(s)...[/]")
        for name in names:
            try:
                result = server_mgr.execute(name, remote_cmd)
                if result.get("exit_code") == 0:
                    console.print(f"  [green]{name}: Deployed[/]")
                else:
                    console.print(f"  [red]{name}: Failed — {result.get('stderr', '')[:80]}[/]")
            except Exception as e:
                console.print(f"  [red]{name}: Error — {e}[/]")

    elif args.action == "remove-managed":
        name = args.name
        saved = load_keys()
        if name not in saved:
            console.print(f"[red]Managed key '{name}' not found[/]")
            return
        del saved[name]
        save_keys(saved)
        console.print(f"[green]Removed '{name}' from managed keys[/]")

    else:
        console.print("[dim]Use: cm keys generate|list|show|deploy|remove-managed[/]")


def cmd_config(args):
    """List, export, import, or show CloudMesh configuration files."""
    config_dir = resolve_base_dir()
    config_files = {
        "database": config_dir / "cloudmesh.db",
        "config": config_dir / "config.json",
        "servers": config_dir / "data" / "servers.json",
        "node_keys": config_dir / ".node_keys.json",
        "secret_key": config_dir / ".secret.key",
        "relays": config_dir / ".relays.json",
        "node_relay": config_dir / ".node_relay.json",
        "server_health": config_dir / ".server_health.json",
        "node_drain": config_dir / ".node_drain.json",
        "groups": config_dir / "data" / "groups.json",
        "aliases": config_dir / ".aliases.json",
        "templates": config_dir / ".templates.json",
        "profiles": config_dir / ".profiles",
        "schedule": config_dir / ".schedule.json",
        "webhooks": config_dir / "data" / "webhooks.json",
        "watchers": config_dir / "data" / "watchers.json",
        "tunnels": config_dir / "data" / "tunnels.json",
        "ssl_domains": config_dir / "data" / "ssl_domains.json",
        "log_sources": config_dir / "data" / "logagg_sources.json",
        "plugins": config_dir / "data" / "plugins.json",
        "acl": config_dir / "data" / "acl.json",
        "alerts": config_dir / "alerts.json",
    }
    private_names = {
        "database", "config", "node_keys", "secret_key",
        "relays", "node_relay", "server_health", "node_drain",
        "webhooks", "acl", "plugins",
    }

    if args.action == "list":
        table = Table(title="Config Files", box=box.ROUNDED)
        table.add_column("Name", style="bold")
        table.add_column("Path")
        table.add_column("Size")
        table.add_column("Modified")
        for name, path in config_files.items():
            if path.exists():
                size = path.stat().st_size
                mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                table.add_row(name, str(path), f"{size} B", mtime)
            else:
                table.add_row(name, str(path), "[dim]missing[/]", "-")
        console.print(table)

    elif args.action == "export":
        import shutil as _sh
        out_dir = Path(args.output) if args.output else Path(f"cloudmesh_backup_{time.strftime('%Y%m%d_%H%M%S')}")
        if out_dir.exists() and not out_dir.is_dir():
            console.print(f"[red]Export target exists and is not a directory: {out_dir}[/]")
            sys.exit(1)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            console.print(f"[red]Cannot create export directory: {exc}[/]")
            sys.exit(1)
        if os.name != "nt":
            try:
                out_dir.chmod(0o700)
            except OSError:
                pass
        exported = 0
        for name, path in config_files.items():
            if path.exists():
                dst = out_dir / path.name
                if path.is_file():
                    if name == "database":
                        if dst.exists():
                            dst.unlink()
                        with sqlite3.connect(str(path)) as src_conn, sqlite3.connect(str(dst)) as dst_conn:
                            src_conn.backup(dst_conn)
                    else:
                        _sh.copy2(str(path), str(dst))
                    if name in private_names and os.name != "nt":
                        try:
                            dst.chmod(0o600)
                        except OSError:
                            pass
                    exported += 1
                elif path.is_dir():
                    _sh.copytree(str(path), str(dst), dirs_exist_ok=True)
                    exported += 1
        console.print(f"[green]Exported {exported} config file(s) to {out_dir}[/]")

    elif args.action == "import":
        import shutil as _sh
        src_dir = Path(args.source)
        if not src_dir.exists() or not src_dir.is_dir():
            console.print(f"[red]Source directory not found: {src_dir}[/]")
            sys.exit(1)
        imported = 0
        for f in src_dir.iterdir():
            for name, path in config_files.items():
                if f.name == path.name or (path.suffix == ".json" and f.name == path.stem):
                    if f.is_file():
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if name == "database":
                            for wal_ext in ("-wal", "-shm"):
                                wal_file = Path(f"{path}{wal_ext}")
                                try:
                                    wal_file.unlink()
                                except FileNotFoundError:
                                    pass
                        _sh.copy2(str(f), str(path))
                        if name in private_names and os.name != "nt":
                            try:
                                path.chmod(0o600)
                            except OSError:
                                pass
                        imported += 1
                        console.print(f"  [green]Restored {name}[/]")
                    elif f.is_dir():
                        _sh.copytree(str(f), str(path), dirs_exist_ok=True)
                        imported += 1
                        console.print(f"  [green]Restored {name}[/]")
                    break
        console.print(f"[green]Imported {imported} config file(s)[/]")

    elif args.action == "show":
        name = args.name
        if name not in config_files:
            console.print(f"[red]Unknown config: {name}. Available: {', '.join(config_files.keys())}[/]")
            return
        path = config_files[name]
        if not path.exists():
            console.print(f"[dim]{name}: not found[/]")
            return
        if name == "secret_key":
            console.print(Panel(f"[dim]Encrypted key material ({path.stat().st_size} B, redacted)[/]", title=f"Config: {name}", border_style="cyan"))
            return
        if name in {"database", "config"}:
            console.print(Panel(f"[dim]Binary/encrypted state file ({path.stat().st_size} B)[/]", title=f"Config: {name}", border_style="cyan"))
            return
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                # A webhook's whole URL is the credential, so redact `url` only
                # for the files that store one.
                extra = {"url"} if name in {"webhooks", "alerts"} else frozenset()
                safe_data = _redact_config_preview(
                    data, _SECRET_CONFIG_KEYS | extra
                )
                console.print(Panel(json.dumps(safe_data, indent=2)[:2000], title=f"Config: {name}", border_style="cyan"))
            except Exception:
                content = path.read_text(encoding="utf-8", errors="replace")[:2000]
                console.print(Panel(content, title=f"Config: {name}", border_style="cyan"))
        else:
            console.print(f"[dim]{name}: directory with {len(list(path.iterdir()))} items[/]")

    else:
        console.print("[dim]Use: cm config list|export|import|show[/]")


def cmd_completions(args):
    shell = args.shell or "bash"
    contexts = set(COMPLETION_SUBCOMMANDS) | set(COMPLETION_OPTIONS)

    def render_cases(mapping, quote, use_array):
        lines = []
        for context, values in mapping.items():
            pattern = quote(context) if context else '""'
            joined = " ".join(values)
            assignment = (
                f"candidates=({joined})"
                if use_array
                else f'candidates="{joined}"'
            )
            lines.append(f"        {pattern}) {assignment} ;;")
        return "\n".join(lines)

    def render_powershell_map(mapping):
        entries = []
        for context, values in mapping.items():
            formatted_values = ", ".join(f'"{value}"' for value in values)
            entries.append(f'    "{context}" = @({formatted_values})')
        return "\n".join(entries)

    if shell == "bash":
        context_patterns = "|".join(
            shlex.quote(context) for context in sorted(contexts)
        )
        subcommand_cases = render_cases(
            {"": COMPLETION_COMMANDS, **COMPLETION_SUBCOMMANDS}, shlex.quote, False
        )
        option_cases = render_cases(COMPLETION_OPTIONS, shlex.quote, False)
        script = f'''#!/bin/bash
_cloudmesh_completions() {{
    local cur context candidate token candidates i
    COMPREPLY=()
    cur="${{COMP_WORDS[COMP_CWORD]}}"
    context=""
    for ((i=1; i<COMP_CWORD; i++)); do
        token="${{COMP_WORDS[i]}}"
        [[ "$token" == -* ]] && continue
        candidate="${{context:+$context }}$token"
        case "$candidate" in
            {context_patterns}) context="$candidate" ;;
        esac
    done
    if [[ "$cur" == -* ]]; then
        case "$context" in
{option_cases}
            *) candidates="--help -h" ;;
        esac
    else
        case "$context" in
{subcommand_cases}
            *) candidates="" ;;
        esac
    fi
    COMPREPLY=( $(compgen -W "$candidates" -- "$cur") )
    return 0
}}
complete -F _cloudmesh_completions cm 2>/dev/null
complete -F _cloudmesh_completions cloudmesh 2>/dev/null
'''
        out_path = Path(args.output) if args.output else Path("cloudmesh-completions.bash")
        out_path.write_text(script, encoding="utf-8", newline="\n")
        console.print(f"[green]Bash completions saved to {out_path}[/]")
        console.print(f"[dim]Source it: source {out_path}[/]")

    elif shell == "zsh":
        context_patterns = "|".join(
            f'"{context}"' for context in sorted(contexts)
        )
        subcommand_cases = render_cases(
            {"": COMPLETION_COMMANDS, **COMPLETION_SUBCOMMANDS},
            lambda value: f'"{value}"',
            True,
        )
        option_cases = render_cases(
            COMPLETION_OPTIONS, lambda value: f'"{value}"', True
        )
        script = f'''#compdef cm cloudmesh

_cloudmesh() {{
    local -a commands
    commands=(
        'server:Manage servers/devices'
        'metrics:Export Prometheus metrics'
        'monitor:Monitor resources'
        'wait:Wait until resources drop below threshold'
        'dashboard:Show dashboard'
        'run:Run command on servers'
        'plan:Distribution plan'
        'transfer:Transfer files'
        'sync:Sync directories'
        'history:Resource history'
        'deploy:Deploy packages'
        'alerts:Manage alerts'
        'group:Manage device groups'
        'service:Background service'
        'compare:Compare devices'
        'cmdlog:Command log'
        'slice:File distribution'
        'queue:Resource-aware node job queue'
        'relay:Outbound TLS relay for NATed nodes'
        'autosync:Auto-sync directories'
        'interactive:Interactive mode'
        'backup:Backup management'
        'watch:Real-time monitoring dashboard'
        'ping:Ping all servers'
        'uptime:Show uptime'
        'top:Top processes'
        'disk:Disk usage'
        'network:Network info'
        'who:Logged in users'
        'find:Search files'
        'logs:Recent logs'
        'export:Export config'
        'import:Import config'
        'encrypt:Encrypt file'
        'decrypt:Decrypt file'
        'speed:Network speed test'
        'scan:Scan subnet'
        'cleanup:Clean old files'
        'report:Generate report'
        'alias:Manage aliases'
        'version:Version info'
        'doctor:Security check'
        'update:Update from GitHub'
        'status:Server status'
        'discover:Auto-discover nodes'
        'bench:Benchmark'
        'schedule:Schedule commands'
        'notify:Notifications'
        'api:REST API server'
        'panic:Emergency key rotate'
        'tripwire:Tripwire keys'
        'tw:Tripwire key alias'
        'triw:Tripwire key alias'
        'weather:Resource forecast'
        'trust:Distributed trust'
        'profile:Config profiles'
        'audit:Security audit'
        'ssh:Quick SSH command'
        'template:Command templates'
        'map:Network map'
        'docker:Docker management'
        'firewall:Firewall rules'
        'ssl:SSL certificate check'
        'logagg:Log aggregation'
        'reshistory:Resource history'
        'plugins:Plugin management'
        'acl:Access control'
        'webhooks:Webhook management'
        'watcher:Process watchers'
        'tunnel:SSH tunnels'
        'database:Database management'
        'migrate:Migrate legacy JSON to SQLite'
        'storage:Manage SQLite storage backups'
        'drift:Detect managed configuration drift'
        'diagnose:Smart health diagnostics'
        'node:Cloud node management'
        'exec:Execute on nodes'
        'keys:SSH key management'
        'config:Config management'
        'completions:Shell completions'
        'test:Test connection or run test suite'
    )
    _arguments -s -S \\
        '1:command:->commands' \\
        '*::arg:->args'
    case $state in
        commands) _describe 'command' commands ;;
        args) _cloudmesh_args ;;
    esac
}}
_cloudmesh_args() {{
    local context="" candidate token cur i
    local -a candidates
    cur="${{words[CURRENT]}}"
    for ((i=2; i<CURRENT; i++)); do
        token="${{words[i]}}"
        [[ "$token" == -* ]] && continue
        candidate="${{context:+$context }}$token"
        case "$candidate" in
            {context_patterns}) context="$candidate" ;;
        esac
    done
    if [[ "$cur" == -* ]]; then
        case "$context" in
{option_cases}
            *) candidates=(--help -h) ;;
        esac
    else
        case "$context" in
{subcommand_cases}
            *) candidates=() ;;
        esac
    fi
    (( ${{#candidates}} )) && compadd -- "${{candidates[@]}}"
    return 0
}}
_cloudmesh "$@"
'''
        out_path = Path(args.output) if args.output else Path("cloudmesh-completions.zsh")
        out_path.write_text(script, encoding="utf-8", newline="\n")
        console.print(f"[green]Zsh completions saved to {out_path}[/]")
        console.print(f"[dim]Source it: source {out_path}[/]")

    elif shell == "powershell":
        powershell_subcommands = render_powershell_map(COMPLETION_SUBCOMMANDS)
        powershell_options = render_powershell_map(COMPLETION_OPTIONS)
        powershell_commands = ", ".join(
            f'"{command}"' for command in COMPLETION_COMMANDS
        )
        powershell_contexts = ", ".join(
            f'"{context}"' for context in sorted(contexts)
        )
        script = f'''Register-ArgumentCompleter -Native -CommandName cm, cloudmesh -ScriptBlock {{
    param($wordToComplete, $commandAst, $cursorPosition)
    $commands = @({powershell_commands})
    $subcommands = @{{
{powershell_subcommands}
    }}
    $options = @{{
{powershell_options}
    }}
    $knownContexts = @({powershell_contexts})
    $parts = @($commandAst.CommandElements | ForEach-Object {{
        $_.Extent.Text.Trim([char[]]@([char]34, [char]39))
    }})
    if ($parts.Count -gt 0 -and $parts[0] -in @("cm", "cloudmesh")) {{
        $parts = @($parts | Select-Object -Skip 1)
    }}
    if ($wordToComplete -and $parts.Count -gt 0 -and $parts[-1] -eq $wordToComplete) {{
        $parts = @($parts | Select-Object -First ($parts.Count - 1))
    }}
    $context = ""
    foreach ($part in $parts) {{
        if ($part.StartsWith("-")) {{ continue }}
        $candidate = if ($context) {{ "$context $part" }} else {{ $part }}
        if ($candidate -in $knownContexts) {{ $context = $candidate }}
    }}
    if ($wordToComplete.StartsWith("-")) {{
        $candidates = $options[$context]
        if (-not $candidates) {{ $candidates = @("--help", "-h") }}
    }} elseif ($context) {{
        $candidates = $subcommands[$context]
    }} else {{
        $candidates = $commands
    }}
    $candidates | Where-Object {{ $_ -like "$wordToComplete*" }} |
        ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }}
}}
'''
        out_path = Path(args.output) if args.output else Path("cloudmesh-completions.ps1")
        out_path.write_text(script, encoding="utf-8", newline="\n")
        console.print(f"[green]PowerShell completions saved to {out_path}[/]")
        console.print(f"[dim]Import it: . {out_path}[/]")

    else:
        console.print(f"[red]Unsupported shell: {shell}. Use bash, zsh, or powershell[/]")

def cmd_discover(args):
    console.print(f"[cyan]Scanning {args.subnet}.1-255 on port {args.port}...[/]")
    found = discover_network(args.subnet, args.port, args.timeout)
    if found:
        table = Table(title="Discovered Nodes", box=box.ROUNDED)
        table.add_column("IP", style="bold")
        table.add_column("Port")
        table.add_column("Status")
        for n in found:
            table.add_row(n["ip"], str(n["port"]), f"[green]{n['status']}[/]")
        console.print(table)
        console.print(f"\n[green]Found {len(found)} node(s)[/]")
    else:
        console.print("[dim]No nodes found[/]")


def cmd_bench(args):
    if args.server:
        _, server_mgr, *_ = init_components()
        console.print(f"[cyan]Benchmarking {args.server}...[/]")
        try:
            result = run_full_benchmark(server_mgr, args.server)
        except Exception as exc:
            console.print(f"[red]Benchmark failed: {exc}[/]")
            sys.exit(1)
    else:
        console.print("[cyan]Running local benchmark...[/]")
        result = run_full_benchmark()
    table = Table(title="Benchmark Results", box=box.ROUNDED)
    table.add_column("Test", style="bold")
    table.add_column("Result")
    cpu = result.get("cpu")
    cpu_score = cpu.get("score") if isinstance(cpu, dict) else result.get("cpu_score")
    if cpu_score is not None:
        table.add_row("CPU Score", str(cpu_score))
    disk = result.get("disk")
    if isinstance(disk, dict):
        table.add_row("Disk Write", f"{disk.get('write_mb_s', '?')} MB/s")
        table.add_row("Disk Read", f"{disk.get('read_mb_s', '?')} MB/s")
    elif "w" in result and "r" in result:
        table.add_row("Disk Write", f"{result['w']} MB/s")
        table.add_row("Disk Read", f"{result['r']} MB/s")
    ram = result.get("ram")
    if isinstance(ram, dict):
        table.add_row("RAM Alloc", f"{ram.get('alloc_time', '?')}s")
    console.print(table)


def cmd_schedule(args):
    mgr = ScheduleManager()
    if args.action == "add":
        mgr.add(args.name, args.sch_cmd, args.interval, args.server)
        console.print(f"[green]Scheduled '{args.name}' every {args.interval}s[/]")
    elif args.action == "remove":
        if mgr.remove(args.name):
            console.print(f"[green]Removed '{args.name}'[/]")
        else:
            console.print(f"[red]Not found '{args.name}'[/]")
    elif args.action == "list":
        schedules = mgr.list_all()
        if not schedules:
            console.print("[dim]No schedules[/]")
            return
        table = Table(title="Schedules", box=box.ROUNDED)
        table.add_column("Name", style="bold")
        table.add_column("Command")
        table.add_column("Interval")
        table.add_column("Next Run")
        table.add_column("Runs")
        for name, s in schedules.items():
            next_run = mgr.get_next_run(name)
            status = "[green]ON[/]" if s["enabled"] else "[red]OFF[/]"
            table.add_row(name, s["command"][:40], f"{s['interval']}s", next_run or "disabled", f"{s['run_count']} {status}")
        console.print(table)
    elif args.action == "toggle":
        if mgr.toggle(args.name):
            console.print(f"[green]Toggled '{args.name}'[/]")
        else:
            console.print(f"[red]Not found '{args.name}'[/]")


def cmd_notify(args):
    mgr = NotifyManager()
    try:
        if args.action == "setup-telegram":
            mgr.setup_telegram(args.token, args.chat_id)
            console.print("[green]Telegram configured![/]")
            mgr.send_telegram("CloudMesh notification test!")
            console.print("[dim]Test message sent[/]")
        elif args.action == "setup-discord":
            mgr.setup_discord(args.webhook)
            console.print("[green]Discord configured![/]")
            mgr.send_discord("CloudMesh notification test!")
            console.print("[dim]Test message sent[/]")
        elif args.action == "send":
            results = mgr.notify(args.message)
            for k, v in results.items():
                icon = "[green]OK[/]" if v else "[red]FAIL[/]"
                console.print(f"  {icon} {k}")
        elif args.action == "status":
            status = mgr.get_status()
            for k, v in status.items():
                console.print(f"  [bold]{k}:[/] {v}")
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(2)


def cmd_api(args):
    allow_commands = getattr(args, "allow_command", None) or []
    enable_exec = bool(getattr(args, "enable_exec", False))
    if allow_commands and not enable_exec:
        console.print("[red]--allow-command requires --enable-exec[/]")
        sys.exit(2)

    api_key_file = getattr(args, "api_key_file", None)
    if api_key_file:
        try:
            api_key = load_api_key_file(api_key_file)
        except ValueError as e:
            console.print(f"[red]{e}[/]")
            sys.exit(2)
    else:
        api_key = secrets.token_hex(32)

    _, server_mgr, monitor, *_ = init_components()
    keys = _load_node_keys()
    api = CloudMeshAPI(
        server_mgr,
        monitor,
        keys,
        args.port,
        api_key=api_key,
        enable_exec=enable_exec,
        exec_allowlist=allow_commands or None,
    )
    port = api.start()
    console.print(f"[green]API running on http://127.0.0.1:{port}[/]")
    if api_key_file:
        console.print(f"[dim]Using API key from {api_key_file}[/]")
    else:
        console.print(f"[bold yellow]API Key: {api.api_key}[/]")
    console.print("[dim]Use header: X-Api-Key: <key>[/]")
    if enable_exec:
        console.print("[dim]Endpoints: /api/status, /api/servers, /api/nodes, /api/exec/{server}?cmd={command}[/]")
    else:
        console.print("[dim]Endpoints: /api/status, /api/servers, /api/nodes[/]")
        console.print("[dim]/api/exec is disabled; restart with --enable-exec to allow it[/]")
    console.print("[dim]Press Ctrl+C to stop[/]")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        console.print("\n[dim]API stopped[/]")
    finally:
        stop = getattr(api, "stop", None)
        if stop:
            stop()


def cmd_profile(args):
    try:
        if args.action == "save":
            security, server_mgr, *_ = init_components()
            storage = getattr(server_mgr, "storage", None)
            mgr = ProfileManager(security=security)
            config = snapshot_full_config(security, storage=storage)
            mgr.save_profile(args.name, config)
            console.print(f"[green]Profile '{args.name}' saved[/]")
        elif args.action == "load":
            security, server_mgr, *_ = init_components()
            storage = getattr(server_mgr, "storage", None)
            mgr = ProfileManager(security=security)
            config = mgr.load_profile(args.name)
            if config is not None:
                restore_full_config(security, config, storage=storage)
                console.print(f"[green]Profile '{args.name}' loaded[/]")
            else:
                console.print(f"[red]Profile '{args.name}' not found[/]")
        else:
            mgr = ProfileManager()
            if args.action == "list":
                profiles = mgr.list_profiles()
                if not profiles:
                    console.print("[dim]No profiles[/]")
                    return
                for p in profiles:
                    console.print(f"  {p}")
            elif args.action == "delete":
                if mgr.delete_profile(args.name):
                    console.print(f"[green]Profile '{args.name}' deleted[/]")
                else:
                    console.print(f"[red]Profile '{args.name}' not found[/]")
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(2)


def cmd_audit(args):
    _, server_mgr, *_ = init_components()
    known = server_mgr.list_servers()
    if args.name:
        if args.name not in known:
            console.print(f"[red]Server '{args.name}' not found.[/]")
            sys.exit(1)
        names = [args.name]
    else:
        names = known
    if not names:
        console.print("[dim]No servers configured.[/]")
        return
    for name in names:
        console.print(f"[cyan]Auditing {name}...[/]")
        checks = audit_server(server_mgr, name)
        table = Table(title=f"Security Audit: {name}", box=box.ROUNDED)
        table.add_column("Check", style="bold")
        table.add_column("Result")
        table.add_column("Risk")
        for c in checks:
            risk_color = "red" if c["risk"] == "high" else "yellow" if c["risk"] == "medium" else "green" if c["risk"] == "low" else "dim"
            table.add_row(c["check"], c["result"], f"[{risk_color}]{c['risk']}[/]")
        console.print(table)


def cmd_ssh(args):
    _, server_mgr, *_ = init_components()
    try:
        if args.name:
            if args.name not in server_mgr.list_servers():
                console.print(f"[red]Server '{args.name}' not found.[/]")
                sys.exit(1)
            info = server_mgr.get_server_info(args.name)
            cmd = quick_ssh(info["host"], info["user"], info.get("port", 22), info.get("key_path"))
            console.print(f"[cyan]{cmd}[/]")
            console.print("[dim]Run this command to connect[/]")
            return
        if not args.host:
            console.print("[red]Pass --name (-n) for a configured server or --host (-H) for a direct host.[/]")
            sys.exit(2)
        cmd = quick_ssh(args.host, args.user or "root", args.port)
        console.print(f"[cyan]{cmd}[/]")
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(2)


def cmd_template(args):
    mgr = TemplateManager()
    if args.action == "add":
        mgr.add(args.name, args.tmpl_cmd, args.desc or "")
        console.print(f"[green]Template '{args.name}' added[/]")
    elif args.action == "list":
        templates = mgr.list_all()
        if not templates:
            console.print("[dim]No templates[/]")
            return
        table = Table(title="Templates", box=box.ROUNDED)
        table.add_column("Name", style="bold")
        table.add_column("Command")
        table.add_column("Description")
        for name, t in templates.items():
            table.add_row(name, t["command"][:50], t.get("description", "")[:30])
        console.print(table)
    elif args.action == "run":
        kwargs = {}
        if args.params:
            for p in args.params.split(","):
                if "=" in p:
                    k, v = p.split("=", 1)
                    kwargs[k.strip()] = v.strip()
        cmd = mgr.render(args.name, **kwargs)
        if cmd:
            console.print(f"[cyan]{cmd}[/]")
        else:
            console.print(f"[red]Template '{args.name}' not found[/]")
    elif args.action == "remove":
        if mgr.remove(args.name):
            console.print(f"[green]Template '{args.name}' removed[/]")
        else:
            console.print(f"[red]Not found '{args.name}'[/]")


def cmd_map(args):
    _, server_mgr, *_ = init_components()
    keys = _load_node_keys()
    nodes = generate_network_map(server_mgr, keys)
    if not nodes:
        console.print("[dim]No servers or nodes configured[/]")
        return
    console.print()
    console.print(Panel("[bold bright_blue]Network Map[/]", border_style="bright_blue"))
    console.print()
    table = Table(box=box.ROUNDED, show_header=True, header_style="bold cyan")
    table.add_column("Name", style="bold")
    table.add_column("Type")
    table.add_column("Host")
    table.add_column("Status")
    for n in nodes:
        status_color = "green" if n["status"] in ("connected", "configured") else "red" if n["status"] == "error" else "yellow"
        table.add_row(n["name"], n["type"], n["host"], f"[{status_color}]{n['status']}[/]")
    console.print(table)
    console.print(f"\n[bold]Total:[/] {len(nodes)} device(s)")
    console.print()


def cmd_node_dashboard(args):
    keys = _load_node_keys()
    if not keys:
        console.print("[dim]No nodes configured.[/]")
        return
    console.print()
    console.print(Panel("[bold bright_blue]CloudMesh Node Dashboard[/]", border_style="bright_blue"))
    console.print()
    table = Table(box=box.ROUNDED, show_header=True, header_style="bold cyan")
    table.add_column("Node", style="bold")
    table.add_column("Status")
    table.add_column("CPU", min_width=22)
    table.add_column("RAM", min_width=22)
    table.add_column("Weight")
    for name, info in keys.items():
        client = NodeClient.from_config(info, name=name)
        online = client.ping()
        if online:
            metrics = client.get_metrics()
            if metrics:
                cpu = metrics.get("cpu_percent") or 0
                ram = (metrics.get("ram") or {}).get("percent", 0)
                cpu_free = 100 - cpu
                ram_free = (metrics.get("ram") or {}).get("free_gb", 0)
                weight = round(cpu_free * 0.5 + min(ram_free * 2, 50) * 0.3, 1)
                cpu_color = "green" if cpu < 50 else "yellow" if cpu < 80 else "red"
                filled = int(cpu / 5)
                bar = f"[{cpu_color}]{'█' * filled}{'░' * (20 - filled)}[/] {cpu}%"
                ram_filled = int(ram / 5)
                ram_color = "green" if ram < 50 else "yellow" if ram < 80 else "red"
                ram_bar = f"[{ram_color}]{'█' * ram_filled}{'░' * (20 - ram_filled)}[/] {ram}%"
                table.add_row(name, "[green]ONLINE[/]", bar, ram_bar, str(weight))
            else:
                table.add_row(name, "[green]ONLINE[/]", "[dim]N/A[/]", "[dim]N/A[/]", "0")
        else:
            table.add_row(name, "[red]OFFLINE[/]", "[dim]N/A[/]", "[dim]N/A[/]", "0")
    console.print(table)
    console.print()


def _alias_docker(args, action):
    args.action = action
    cmd_docker(args)

def _alias_docker_exec(args):
    args.action = "exec"
    args.container = getattr(args, "container", "")
    args.cmd = getattr(args, "dc_cmd", "")
    args.server = getattr(args, "server", None)
    cmd_docker(args)

def _alias_docker_logs(args):
    args.action = "logs"
    args.container = getattr(args, "container", "")
    args.server = getattr(args, "server", None)
    args.lines = getattr(args, "lines", 50)
    cmd_docker(args)

def _alias_firewall(args, action):
    args.action = action
    args.server = getattr(args, "server", None)
    cmd_firewall(args)

def _alias_firewall_add(args):
    if not hasattr(args, "rule_action") and getattr(args, "action", None) not in (
        None,
        "add-rule",
    ):
        args.rule_action = args.action
    args.action = "add-rule"
    cmd_firewall(args)

def _alias_ssl(args, action):
    args.action = action
    if not hasattr(args, "domain"):
        args.domain = ""
    if not hasattr(args, "port"):
        args.port = 443
    cmd_ssl(args)

def _alias_logagg_search(args):
    args.action = "search"
    cmd_logagg(args)

def _alias_plugin_run(args):
    args.action = "run"
    cmd_plugins(args)

def _alias_webhook_send(args):
    args.action = "send"
    args.name = getattr(args, "name", None)
    args.event = getattr(args, "event", "alert")
    cmd_webhooks(args)

def _alias_watcher(args, action):
    args.action = action
    cmd_watcher(args)

def _alias_tunnel_add(args):
    args.action = "add"
    args.remote_host = "127.0.0.1"
    cmd_tunnel(args)

def _alias_tunnel_start(args):
    args.action = "start"
    cmd_tunnel(args)

def _alias_tunnel_stop(args):
    args.action = "stop"
    cmd_tunnel(args)

def _alias_db_query(args):
    args.action = "query"
    args.host = "127.0.0.1"
    args.port = None
    args.user = "root"
    cmd_database(args)

def _alias_db_backup(args):
    """Set database backup defaults on `args` and dispatch to cmd_database.

    Use remote /tmp and database host 127.0.0.1 as root with the engine's
    default port. Handler errors propagate.
    """
    args.action = "backup"
    args.path = "/tmp"  # nosec B108 -- default for a remote destination directory, not a local temp file
    args.host = "127.0.0.1"
    args.port = None
    args.user = "root"
    cmd_database(args)

def _alias_db_status(args):
    args.action = "status"
    args.host = "127.0.0.1"
    args.port = None
    args.user = "root"
    cmd_database(args)

def _alias_acl(args, action):
    args.action = action
    cmd_acl(args)

def _alias_acl_add(args):
    args.action = "add-user"
    cmd_acl(args)

def _alias_acl_rm(args):
    args.action = "remove-user"
    cmd_acl(args)


# === 5 NEW FEATURES (v1.2.0) ===


def cmd_panic(args):
    """Set up, execute, or manage Shamir-share-based or direct panic key rotation."""
    # Built up front: the `rotate` and `retry-pending` branches below need it,
    # and binding it only after them raised UnboundLocalError.
    panic = PanicManager()
    if hasattr(args, "panic_action") and args.panic_action:
        shamir = ShamirPanicManager()
        if args.panic_action == "setup":
            shares = shamir.setup_shares()
            console.print(Panel("[bold red]PANIC SHARES GENERATED[/]", border_style="red"))
            console.print("[yellow]Store each share on a separate device. You need 2 of 3 to execute panic.[/]")
            console.print(f"[dim]Threshold: 2 of {len(shares)} shares[/]\n")
            for s in shares:
                console.print(f"  [bold]Share #{s['id']}[/] ({s['label']})")
                console.print(f"    {s['share']}")
                console.print()
            console.print("[red bold]IMPORTANT: These shares cannot be recovered if lost![/]")
            return
        elif args.panic_action == "execute":
            if not args.share:
                console.print("[red]Need at least 2 --share IDs to execute panic[/]")
                return
            console.print(Panel("[bold red]PANIC — Executing with Shamir Shares[/]", border_style="red"))
            console.print(f"[yellow]Using shares: {args.share}[/]")
            actions, error = shamir.execute_with_shares(args.share)
            if error:
                console.print(f"[red]FAILED: {error}[/]")
                return
            for action in actions:
                console.print(f"  [green]+[/] {action}")
            console.print()
            console.print("[red bold]Panic complete. All keys rotated.[/]")
            return
        elif args.panic_action == "shares":
            info = shamir.get_shares_info()
            if not info:
                console.print("[dim]No shares configured. Run: cm panic setup[/]")
                return
            table = Table(title="Panic Shares", box=box.ROUNDED)
            table.add_column("ID", style="bold")
            table.add_column("Label")
            table.add_column("Created")
            for s in info["shares"]:
                table.add_row(str(s["id"]), s["label"], s["created_at"][:19])
            console.print(table)
            console.print(f"[dim]Threshold: {info['threshold']} of {info['n_shares']} shares required[/]")
            return
        elif args.panic_action == "rotate":
            console.print(Panel("[bold red]PANIC ROTATE — Rotating keys on all remote nodes[/]", border_style="red"))
            for action in panic.rotate_node_keys():
                if action.startswith("Rotated '") or action.startswith("Rotated auth"):
                    console.print(f"  [green]+[/] {action}")
                else:
                    console.print(f"  [yellow]![/] {action}")
            return
        elif args.panic_action == "retry-pending":
            console.print(Panel("[bold yellow]Retrying pending key rotations...[/]", border_style="yellow"))
            actions = panic.retry_pending()
            for action in actions:
                console.print(f"  [green]+[/] {action}")
            return

    if args.dry_run:
        console.print(Panel("[bold red]PANIC — Dry Run[/]", border_style="red"))
        actions = panic.dry_run()
        for action_type, desc in actions:
            console.print(f"  [yellow]{action_type}[/]: {desc}")
        console.print("\n[dim]No changes made (dry run)[/]")
        return

    console.print(Panel("[bold red]PANIC — Executing Emergency Reset[/]", border_style="red"))
    console.print("[yellow]Rotating all encryption keys and node auth keys...[/]")
    actions = panic.execute_panic()
    for action in actions:
        console.print(f"  [green]+[/] {action}")
    console.print()
    console.print("[red bold]All keys rotated. Re-add nodes with new auth keys.[/]")


def cmd_tripwire(args):
    tw = TripwireManager()
    if args.tripwire_action == "plant":
        key = tw.plant(args.node, args.host, args.port)
        console.print(Panel("[bold red]TRIPWIRE PLANTED[/]", border_style="red"))
        console.print(f"  [bold]Node:[/] {args.node}")
        console.print(f"  [bold]Host:[/] {args.host}:{args.port}")
        console.print(f"  [bold]Key:[/]  {key}")
        console.print("\n[yellow]If anyone connects with this key, it's a 100% confirmed breach.[/]")
        console.print("[dim]Do NOT use this key. Store it somewhere safe as proof.[/]")
    elif args.tripwire_action == "list":
        tripwires = tw.list_tripwires()
        if not tripwires:
            console.print("[dim]No tripwires planted.[/]")
            return
        table = Table(title="Tripwire Keys", box=box.ROUNDED)
        table.add_column("Node", style="bold")
        table.add_column("Host")
        table.add_column("Planted At")
        table.add_column("Key (masked)")
        for name, info in tripwires.items():
            table.add_row(name, f"{info['host']}:{info['port']}", info["planted_at"][:19], info["key_masked"])
        console.print(table)
    elif args.tripwire_action == "remove":
        result = tw.remove(args.node)
        console.print(f"[green]{result}[/]")
    elif args.tripwire_action == "check":
        triggered = tw.get_triggered()
        if not triggered:
            console.print("[green]No tripwire activations detected.[/]")
            return
        console.print(f"[red bold]ALERT: {len(triggered)} tripwire activation(s) detected![/]")
        table = Table(title="Tripwire Breaches", box=box.ROUNDED)
        table.add_column("Time")
        table.add_column("Source IP")
        table.add_column("Key Hash")
        for entry in triggered:
            table.add_row(entry.get("timestamp", "?")[:19], entry.get("source_ip", "?"), entry.get("key_hash", "?"))
        console.print(table)


def cmd_weather(args):
    weather = WeatherForecast()
    if args.learn:
        _, server_mgr, monitor, *_ = init_components()
        keys = _load_node_keys()
        count = 0
        for name in server_mgr.list_servers():
            try:
                metrics = monitor.get_all_metrics(name)
                weather.learn_from_metrics(name, metrics)
                count += 1
            except Exception:
                pass
        for name, info in keys.items():
            try:
                client = NodeClient.from_config(info, name=name)
                metrics = client.get_metrics()
                weather.learn_from_metrics(name, metrics)
                count += 1
            except Exception:
                pass
        console.print(f"[green]Recorded resource snapshot for {count} server(s)/node(s)[/]")
        return

    if args.clear:
        weather.clear(args.clear if args.clear != "all" else None)
        console.print("[green]Weather data cleared.[/]")
        return

    if args.server:
        pred = weather.predict(args.server, args.hour)
        profile = weather.get_hourly_profile(args.server)
        console.print(Panel(f"[bold]{args.server}[/]", title="Resource Weather", border_style="cyan"))
        table = Table(box=box.ROUNDED)
        table.add_column("Hour", style="bold")
        table.add_column("CPU EMA")
        table.add_column("RAM EMA")
        table.add_column("Samples")
        for slot in profile:
            cpu_str = f"{slot['cpu_ema']:.1f}%" if slot["cpu_ema"] is not None else "—"
            ram_str = f"{slot['ram_ema']:.1f}%" if slot["ram_ema"] is not None else "—"
            table.add_row(str(slot["hour"]), cpu_str, ram_str, str(slot["samples"]))
        console.print(table)
        if pred.get("status") == "predicted":
            shown_h = pred.get("hour", (datetime.now().hour + 1) % 24)
            console.print(f"\n  [cyan]Hour ({shown_h}:00) prediction:[/] CPU {pred['cpu_ema']:.1f}% / RAM {pred['ram_ema']:.1f}%")
        return

    all_preds = weather.predict_all(args.hour)
    if not all_preds:
        console.print("[dim]No weather data collected yet. Run: cm weather --learn[/]")
        return

    table = Table(title="Resource Weather Forecast", box=box.ROUNDED)
    table.add_column("Server", style="bold")
    table.add_column("Target Hour")
    table.add_column("Predicted CPU")
    table.add_column("Predicted RAM")
    table.add_column("Samples")
    target_h = args.hour if args.hour is not None else (datetime.now().hour + 1) % 24
    for name, pred in all_preds.items():
        shown_h = pred.get("hour", target_h)
        if pred.get("status") == "predicted":
            cpu_color = "green" if pred["cpu_ema"] < 50 else "yellow" if pred["cpu_ema"] < 80 else "red"
            table.add_row(name, f"{shown_h}:00", f"[{cpu_color}]{pred['cpu_ema']:.1f}%[/]", f"{pred['ram_ema']:.1f}%", str(pred["samples"]))
        else:
            table.add_row(name, f"{shown_h}:00", "[dim]no data[/]", "[dim]—[/]", "0")
    console.print(table)


def cmd_trust(args):
    gossip = GossipManager()
    if args.scan:
        console.print("[cyan]Scanning all nodes for trust evaluation...[/]")
        _, server_mgr, *_ = init_components()
        keys = _load_node_keys()
        gossip.scan_all(server_mgr, keys)
        console.print("[green]Scan complete.[/]")

    status = gossip.get_trust_status()
    if not status:
        console.print("[dim]No trust data. Run: cm trust --scan[/]")
        return

    table = Table(title="Distributed Trust Status", box=box.ROUNDED)
    table.add_column("Node", style="bold")
    table.add_column("Trust")
    table.add_column("Score")
    table.add_column("Status")
    table.add_column("Reason")

    for name, node in status.items():
        trust_color = "green" if node.get("trust_score", 0) >= 80 else "yellow" if node.get("trust_score", 0) >= 50 else "red"
        status_str = node.get("status", "unknown")
        reason = node.get("reason") or ""
        table.add_row(
            name,
            f"[{trust_color}]{status_str}[/]",
            f"{node.get('trust_score', '?')}",
            status_str,
            reason[:50] if reason else "",
        )

    console.print(table)

    suspicious = gossip.get_suspicious_nodes()
    if suspicious:
        console.print()
        console.print(f"[red bold]WARNING: {len(suspicious)} suspicious node(s) detected![/]")


# === CHECKPOINT COMMANDS (part of node job) ===

def cmd_job_checkpoint(args):
    keys = _load_node_keys()
    if args.name not in keys:
        _error(f"Node '{args.name}' not found.")
        return
    info = keys[args.name]
    client = NodeClient.from_config(info, name=args.name)
    result = client.check_job(args.job_id)
    if not result or result.get("type") == "error" or not result.get("status"):
        console.print("[red]Job not found.[/]")
        return
    jm = JobManager()
    cp_result = jm.checkpoint_job(
        args.job_id,
        stdout=result.get("stdout", ""),
        stderr=result.get("stderr", ""),
        exit_code=result.get("exit_code"),
    )
    if not cp_result:
        progress = 100 if result.get("status") == "completed" else 50
        cp_result = CheckpointManager().save_checkpoint(
            job_id=args.job_id,
            command=result.get("command", ""),
            server=args.name,
            progress=progress,
            stdout=result.get("stdout", ""),
            stderr=result.get("stderr", ""),
            exit_code=result.get("exit_code"),
        )
    if cp_result:
        console.print(f"[green]Job '{args.job_id}' checkpointed successfully.[/]")
    else:
        console.print(f"[red]Failed to checkpoint job '{args.job_id}'.[/]")


def cmd_job_recover(args):
    keys = _load_node_keys()
    alive_nodes = set()
    for node_name, info in keys.items():
        try:
            if NodeClient.from_config(info, name=node_name).ping():
                alive_nodes.add(node_name)
        except Exception:
            pass
    jm = JobManager()
    recoverable = jm.get_recoverable_jobs(alive_nodes)
    if not recoverable:
        console.print("[dim]No recoverable jobs found.[/]")
        return
    table = Table(title="Recoverable Jobs", box=box.ROUNDED)
    table.add_column("Job ID", style="bold")
    table.add_column("Command")
    table.add_column("Original Server")
    table.add_column("Progress")
    table.add_column("Checkpointed At")
    for cp in recoverable:
        table.add_row(
            cp.get("job_id", "?"),
            cp.get("command", "?")[:40],
            cp.get("server", "?"),
            str(cp.get("progress", 0)) + "%",
            cp.get("checkpointed_at", "?")[:19],
        )
    console.print(table)
    if args.relaunch:
        for cp in recoverable:
            target = args.target or next(iter(alive_nodes), None) or cp.get("server", "")
            result = jm.recover_job(cp["job_id"], target)
            if result:
                remote_id = result["new_job_id"]
                if target in keys and cp.get("command"):
                    try:
                        started = NodeClient.from_config(keys[target], name=target).start_job(
                            cp["command"]
                        )
                        if isinstance(started, dict) and started.get("job_id"):
                            remote_id = started["job_id"]
                    except Exception:
                        pass
                console.print(f"[green]Recovered {cp['job_id']} -> new job {remote_id} on {result['server']}[/]")
            else:
                console.print(f"[red]Failed to recover {cp['job_id']}[/]")


def cmd_job_checkpoints(args):
    cp = CheckpointManager()
    checkpoints = cp.list_checkpoints()
    if not checkpoints:
        console.print("[dim]No checkpoints found.[/]")
        return
    table = Table(title="Job Checkpoints", box=box.ROUNDED)
    table.add_column("Job ID", style="bold")
    table.add_column("Command")
    table.add_column("Server")
    table.add_column("Progress")
    table.add_column("Checkpointed At")
    for c in checkpoints:
        table.add_row(
            c.get("job_id", "?"),
            c.get("command", "?")[:40],
            c.get("server", "?"),
            str(c.get("progress", 0)) + "%",
            c.get("checkpointed_at", "?")[:19],
        )
    console.print(table)


def _lookup_handler(cmds, name):
    """Return the handler registered for ``name``.

    A missing entry means the dispatch table and the argparse definitions have
    drifted apart. That used to exit 0 with no output at all, which made broken
    commands look like successes; it now reports the name and exits 1.
    """
    handler = cmds.get(name)
    if handler is None:
        console.print(f"[red]Unknown command: {name}[/]")
        console.print("[dim]Run 'cm --help' to see available commands.[/]")
        sys.exit(1)
    return handler


ALIAS_REGISTRY: dict[str, str] = {}


def _alias_of(subparsers, canonical, alias, help_text):
    """Register ``alias`` with exactly the arguments ``canonical`` accepts.

    Every alias used to be a hand-copy of its canonical parser's add_argument
    calls, and they drifted. `cm mon --local` is advertised in the README and
    in CONTRIBUTING.md but the `mon` parser never declared --local, so it failed
    with "unrecognized arguments". `cm cp` declared `--server`, `--local`, and
    `--direction`, none of which `cmd_transfer` reads, so it could not have
    worked at all. Cloning the actions removes the whole class of bug: there is
    one definition, and the alias cannot disagree with it.

    Actions are shallow-copied and re-parented so neither parser mutates the
    other's state. Each alias records its canonical command in ALIAS_REGISTRY
    so the parity test can check the mapping without re-reading source.
    """
    import copy as _copy

    ALIAS_REGISTRY[alias] = canonical.prog.rsplit(" ", 1)[-1]
    clone = subparsers.add_parser(alias, help=help_text)

    for group in canonical._mutually_exclusive_groups:
        target = clone.add_mutually_exclusive_group()
        for action in group._group_actions:
            new = _copy.copy(action)
            new.container = target
            target._group_actions.append(new)
            if action.option_strings:
                clone._option_string_actions.update(
                    {opt: new for opt in action.option_strings}
                )

    for action in canonical._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        new = _copy.copy(action)
        new.container = clone
        clone._actions.append(new)
        if action.option_strings:
            clone._option_string_actions.update(
                {opt: new for opt in action.option_strings}
            )

    # A required flag stays required, but so does the parser's own requirement
    # bookkeeping; rebuild it from the cloned actions.
    clone._defaults = dict(canonical._defaults)
    return clone


def _relay_client(url):
    """Build an admin client for ``url``, using a stored profile when present.

    A missing profile is not fatal here: the client reports the missing
    credentials as a named ``RelayError`` that the caller prints.
    """
    profile = RelayProfileStore().get(url) or {}
    return RelayAdminClient(
        url,
        profile.get("admin_key"),
        profile.get("relay_fingerprint"),
        ca_file=profile.get("ca_file"),
    )


def _relay_url(args):
    """Resolve ``--relay`` or, when omitted, the single stored profile."""
    url = getattr(args, "relay", None)
    if url:
        return url
    store = RelayProfileStore()
    profiles = store.load()
    if store.last_error:
        raise RelayError(store.last_error)
    if not profiles:
        raise RelayError("no relay profiles configured; run cm relay add first")
    if len(profiles) > 1:
        raise RelayError("multiple relay profiles configured; pass --relay")
    return next(iter(profiles))


def cmd_relay_init(args):
    config_path = Path(args.config or "relay.json")
    try:
        result = init_relay(
            config_path,
            url=args.url,
            bind=args.bind,
            port=args.port,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
            force=args.force,
        )
    except RelayError as exc:
        print(f"Relay init failed: {exc}")
        raise SystemExit(1) from exc

    relay_url = args.url or f"<relay-host>:{args.port}"
    fingerprint = result["relay_fingerprint"]
    print("Relay initialized.")
    print(f"  config: {result['config']}")
    print(f"  admin key (shown once, store it now): {result['admin_key']}")
    print(f"  relay fingerprint: {fingerprint}")
    print()
    print("Trust this relay on the controller:")
    print(
        f"  cm relay add --url {relay_url} --key {result['admin_key']} "
        f"--fingerprint {fingerprint}"
    )
    print()
    print("Enable it on a node (the node dials out to the relay):")
    print(
        f"  cm node relay enable -n <name> --url {relay_url} "
        f"--fingerprint {fingerprint}"
    )
    print()
    print("Start the relay:")
    print(f"  cm relay serve --config {result['config']}")


def cmd_relay_add(args):
    try:
        if not args.fingerprint:
            raise RelayError("--fingerprint is required")
        RelayProfileStore().set(
            args.url,
            args.key,
            args.fingerprint,
            ca_file=args.ca_file,
        )
    except RelayError as exc:
        print(f"Relay add failed: {exc}")
        raise SystemExit(1) from exc
    print(f"Relay profile saved for {args.url}")


def cmd_relay_serve(args):
    try:
        serve_relay(
            Path(args.config or "relay.json"),
            bind=args.bind,
            port=args.port,
        )
    except RelayError as exc:
        print(f"Relay serve failed: {exc}")
        raise SystemExit(1) from exc


def cmd_relay_status(args):
    try:
        url = _relay_url(args)
        reply = _relay_client(url).status()
    except RelayError as exc:
        print(f"Relay status failed: {exc}")
        raise SystemExit(1) from exc

    data = reply.get("data") or {}
    totals = data.get("totals") or {}
    print(f"Relay {url}")
    print(f"  uptime: {data.get('uptime_seconds', 0)}s")
    print(f"  parked: {totals.get('parked', 0)}")
    print(f"  paired: {totals.get('paired', 0)}")
    for relay_id, node in sorted((data.get("nodes") or {}).items()):
        if not isinstance(node, dict):
            continue
        print(
            f"  node {relay_id}: parked={node.get('parked', 0)} "
            f"paired={node.get('paired', 0)}"
        )


def cmd_relay_revoke(args):
    store = NodeRelayStore()
    entry = store.get(args.name)
    if store.last_error:
        print(f"Relay revoke failed: {store.last_error}")
        raise SystemExit(1)
    if not entry:
        print(f"No relay configured for node {args.name}")
        raise SystemExit(1)

    relay_id = entry.get("relay_id")
    url = getattr(args, "relay", None) or entry.get("url")
    try:
        if not relay_id:
            raise RelayError(f"the relay sidecar for {args.name} has no relay_id")
        if not url:
            raise RelayError("pass --relay because the sidecar has no url")
        reply = _relay_client(url).revoke(relay_id)
    except RelayError as exc:
        print(f"Relay revoke failed: {exc}")
        raise SystemExit(1) from exc

    data = reply.get("data") or {}
    if data.get("success"):
        print(f"Revoked relay token for node {args.name} ({relay_id}).")
    else:
        print(f"The relay had no token for node {args.name} ({relay_id}).")


def _add_fleet_arguments(parser):
    """Add the controls shared by `cm run` and `cm group run`."""
    parser.add_argument(
        "--max-workers",
        type=int,
        default=10,
        metavar="N",
        help="Run on at most N targets at once (default: 10)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        metavar="SEC",
        help="Fail a target that does not finish within SEC seconds",
    )
    parser.add_argument(
        "--json",
        "-j",
        action="store_true",
        dest="as_json",
        help="Emit per-target results as JSON",
    )
    parser.add_argument(
        "--allow-failures",
        action="store_true",
        help="Exit 0 even when a target fails",
    )


def build_parser():
    """Build the CloudMesh command-line parser."""
    """Parse process arguments and dispatch the selected CloudMesh command.

    Print help and return when no command is given. Argument parsing may
    raise SystemExit; command handler exceptions propagate.
    """
    parser = argparse.ArgumentParser(prog="cloudmesh", description="CloudMesh - Connect devices & servers into one resource pool")
    parser.add_argument("--version", "-V", action="version", version=f"CloudMesh {get_version()['version']}")
    # `dest="cmd_name"` (not "command"): several subcommands take a positional
    # argument that is also the shell command to execute (`cm run "uptime"`,
    # `cm exec --all "uptime"`, `cm plugins add -c "..."`). Sharing the dest
    # made the positional overwrite the command name, so dispatch looked up
    # cmds["uptime"], found nothing, and the command exited 0 in silence.
    subparsers = parser.add_subparsers(dest="cmd_name", help="Command")

    srv = subparsers.add_parser("server", help="Manage servers/devices")
    srv_sub = srv.add_subparsers(dest="action")
    add_p = srv_sub.add_parser("add", help="Add server/device")
    add_p.add_argument("--name", "-n", required=True)
    add_p.add_argument("--host", "-H", required=True)
    add_p.add_argument("--user", "-u", required=True)
    add_p.add_argument("--port", "-p", type=int, default=22)
    add_p.add_argument("--key", "-k", help="SSH key path")
    add_p.add_argument("--password", help="SSH password")
    rm_p = srv_sub.add_parser("remove", help="Remove server/device")
    rm_p.add_argument("--name", "-n", required=True)
    srv_sub.add_parser("list", help="List all connected nodes")
    status_p = srv_sub.add_parser("status", help="Show server health and active load")
    status_p.add_argument("--name", "-n")
    status_p.add_argument("--json", "-j", action="store_true", dest="as_json")
    test_p = srv_sub.add_parser("test", help="Test connection")
    test_p.add_argument("--name", "-n", required=True)
    info_p = srv_sub.add_parser("info", help="Show node details")
    info_p.add_argument("--name", "-n", required=True)

    met = subparsers.add_parser("metrics", help="Export Prometheus metrics")
    met.add_argument("--name", "-n")
    met.add_argument("--local", "-l", action="store_true")
    met.add_argument("--json", "-j", action="store_true", dest="as_json")

    mon = subparsers.add_parser("monitor", help="Monitor resources")
    mon.add_argument("--name", "-n", help="Server name")
    mon.add_argument("--local", "-l", action="store_true")
    mon.add_argument("--json", "-j", action="store_true", dest="as_json",
                     help="Output as JSON")

    wait_p = subparsers.add_parser(
        "wait", help="Wait until resources drop below a threshold"
    )
    wait_p.add_argument("--name", "-n", help="Server name (default: every server)")
    wait_p.add_argument("--local", "-l", action="store_true", help="This machine")
    wait_p.add_argument("--cpu-below", type=float, metavar="PCT")
    wait_p.add_argument("--ram-below", type=float, metavar="PCT")
    wait_p.add_argument("--disk-below", type=float, metavar="PCT")
    wait_p.add_argument("--timeout", type=float, default=300, metavar="SEC")
    wait_p.add_argument("--interval", type=float, default=10, metavar="SEC")

    dash = subparsers.add_parser("dashboard", help="Show dashboard")
    dash.add_argument("--live", "-l", action="store_true")
    dash.add_argument("--interval", "-i", type=int, default=5)

    run_p = subparsers.add_parser("run", help="Run command")
    run_p.add_argument("command")
    run_p.add_argument("--best", "-b", action="store_true")
    run_p.add_argument("--servers", "-s")
    _add_fleet_arguments(run_p)

    plan_p = subparsers.add_parser("plan", help="Distribution plan")
    plan_p.add_argument("--tasks", "-t", type=int, default=5)

    trn = subparsers.add_parser("transfer", help="Transfer files")
    trn.add_argument("--file", "-f", help="Local file path")
    trn.add_argument("--remote", "-r", help="Remote file path")
    trn.add_argument("--to-server", help="Upload to server")
    trn.add_argument("--from-server", help="Download from server")
    trn.add_argument("--to", help="Destination path (server-to-server)")

    sy = subparsers.add_parser("sync", help="Sync directories")
    sy.add_argument("--local", "-l", help="Local directory")
    sy.add_argument("--remote-from", help="Remote directory (source)")
    sy.add_argument("--remote-to", help="Remote directory (destination)")
    sy.add_argument("--to-server", help="Sync to server")
    sy.add_argument("--from-server", help="Sync from server")

    hist = subparsers.add_parser("history", help="Resource history")
    hist.add_argument("--name", "-n", help="Server name")
    hist.add_argument("--record", action="store_true", help="Record snapshot")
    hist.add_argument("--stats", help="Show stats for server")
    hist.add_argument("--clear", help="Clear history (server name or 'all')")
    hist.add_argument("--limit", "-l", type=int, default=20)

    dep = subparsers.add_parser("deploy", help="Deploy packages")
    dep.add_argument("--install", "-i", help="Package to install on all nodes")
    dep.add_argument("--check", "-c", help="Check if package installed")
    dep.add_argument("--script", "-s", help="Run script on node")
    dep.add_argument("--server", help="Target node for script")

    alrt = subparsers.add_parser("alerts", help="Manage alerts")
    alrt.add_argument("--add", "-a", help="Add rule: name,metric,threshold[,node][,severity][,cooldown][,operator]")
    alrt.add_argument("--remove", "-r", help="Remove rule by name")
    alrt.add_argument("--list-rules", action="store_true")
    alrt.add_argument("--check", action="store_true", help="Check all rules now")
    alrt.add_argument("--history", action="store_true")
    alrt.add_argument("--limit", "-l", type=int, default=50)

    grp = subparsers.add_parser("group", help="Manage device groups")
    grp_sub = grp.add_subparsers(dest="action")
    grp_sub.add_parser("list", help="List groups")
    cr_p = grp_sub.add_parser("create", help="Create group")
    cr_p.add_argument("--name", "-n", required=True)
    dl_p = grp_sub.add_parser("delete", help="Delete group")
    dl_p.add_argument("--name", "-n", required=True)
    ad_p = grp_sub.add_parser("add", help="Add device to group")
    ad_p.add_argument("--group", "-g", required=True)
    ad_p.add_argument("--device", "-d", required=True)
    rm_p2 = grp_sub.add_parser("remove", help="Remove device from group")
    rm_p2.add_argument("--group", "-g", required=True)
    rm_p2.add_argument("--device", "-d", required=True)
    rn_p = grp_sub.add_parser("run", help="Run command on group")
    rn_p.add_argument("--group", "-g", required=True)
    rn_p.add_argument("command")
    _add_fleet_arguments(rn_p)

    svc = subparsers.add_parser("service", help="Background service")
    svc_sub = svc.add_subparsers(dest="action")
    st_p = svc_sub.add_parser("start", help="Start service")
    st_p.add_argument("--interval", "-i", type=int, default=60)
    svc_sub.add_parser("stop", help="Stop service")
    svc_sub.add_parser("status", help="Service status")
    lg_p = svc_sub.add_parser("logs", help="Service logs")
    lg_p.add_argument("--limit", "-l", type=int, default=20)

    cmp = subparsers.add_parser("compare", help="Compare devices")
    cmp.add_argument("--devices", "-d", help="Comma-separated device names")

    cl = subparsers.add_parser("cmdlog", help="Command history")
    cl.add_argument("--search", "-s", help="Search commands")
    cl.add_argument("--clear", action="store_true", help="Clear log")
    cl.add_argument("--limit", "-l", type=int, default=20)
    cl.add_argument("--verify", action="store_true", help="Verify command log chain integrity")

    subparsers.add_parser("interactive", help="Interactive TUI mode")

    node = subparsers.add_parser("node", help="Manage cloud nodes (via socket)")
    node_sub = node.add_subparsers(dest="action")
    na_p = node_sub.add_parser("add", help="Add a cloud node")
    na_p.add_argument("--name", "-n", required=True)
    na_p.add_argument("--host", "-H", default=None)
    na_p.add_argument("--port", "-p", type=int, default=9999)
    na_p.add_argument("--auth-key", "-k", required=True)
    na_p.add_argument("--tls", action="store_true",
                      help="Use TLS and verify the node certificate")
    na_p.add_argument("--ca-file", help="CA certificate file for a private node certificate")
    na_p.add_argument("--relay", default=None,
                      help="Reach the node through this relay (host:port)")
    na_p.add_argument("--ssh-host", default=None,
                      help="SSH address used to install relay mode")
    na_p.add_argument("--ssh-user", default=None,
                      help="SSH user used to install relay mode")
    na_p.add_argument("--ssh-key", default=None, help="SSH key for relay setup")
    na_p.add_argument("--ssh-port", type=int, default=22)
    na_p.add_argument("--pool", type=int, default=4,
                      help="Parked relay connections per node")
    nr_p = node_sub.add_parser("remove", help="Remove node")
    nr_p.add_argument("--name", "-n", required=True)
    node_sub.add_parser("list", help="List all nodes")
    nt_p = node_sub.add_parser("test", help="Test node connection")
    nt_p.add_argument("--name", "-n", required=True)
    ni_p = node_sub.add_parser("info", help="Node details")
    ni_p.add_argument("--name", "-n", required=True)
    nm_p = node_sub.add_parser("monitor", help="Monitor node resources")
    nm_p.add_argument("--name", "-n")
    ne_p = node_sub.add_parser("exec", help="Execute command on node")
    ne_p.add_argument("--name", "-n", required=True)
    ne_p.add_argument("command")
    ns_p = node_sub.add_parser("install", help="Install node on remote server")
    ns_p.add_argument("--host", "-H", required=True)
    ns_p.add_argument("--user", "-u", required=True)
    ns_p.add_argument("--key", "-k", help="SSH key path")
    node_sub.add_parser("dashboard", help="Show node dashboard")

    gpu_p = node_sub.add_parser("gpu", help="GPU status on nodes")
    gpu_p.add_argument("--name", "-n", help="Node name")

    drain_p = node_sub.add_parser(
        "drain", help="Stop scheduling queue jobs on a node"
    )
    drain_p.add_argument("--name", "-n", required=True)
    drain_p.add_argument("--reason", help="Why the node is out of rotation")

    undrain_p = node_sub.add_parser("undrain", help="Put a drained node back in rotation")
    undrain_p.add_argument("--name", "-n", required=True)

    rotate_key_p = node_sub.add_parser(
        "rotate-key", help="Rotate one node's auth key (no full panic)"
    )
    rotate_key_p.add_argument("--name", "-n", required=True)

    relay_node_p = node_sub.add_parser("relay", help="Route a node through a relay")
    node_relay_sub = relay_node_p.add_subparsers(dest="relay_action")
    nre_p = node_relay_sub.add_parser("enable", help="Install relay mode on a node")
    nre_p.add_argument("--name", "-n", required=True)
    nre_p.add_argument("--relay", required=True)
    nre_p.add_argument("--ssh-host", default=None)
    nre_p.add_argument("--ssh-user", default=None)
    nre_p.add_argument("--ssh-key", default=None)
    nre_p.add_argument("--ssh-port", type=int, default=22)
    nre_p.add_argument("--local", action="store_true",
                       help="Write the config on this machine instead of over SSH")
    nre_p.add_argument("--pool", type=int, default=4)
    nre_p.add_argument("--cert", default=None)
    nre_p.add_argument("--key", default=None)
    nri_p = node_relay_sub.add_parser("import", help="Enroll material generated on the node")
    nri_p.add_argument("--name", "-n", required=True)
    nri_p.add_argument("--relay", required=True)
    nri_p.add_argument("--relay-id", required=True)
    nri_p.add_argument("--token", required=True)
    nri_p.add_argument("--node-fingerprint", required=True)
    nri_p.add_argument("--relay-fingerprint", required=True)
    nrd_p = node_relay_sub.add_parser("disable", help="Remove relay mode from a node")
    nrd_p.add_argument("--name", "-n", required=True)
    nrd_p.add_argument("--relay", required=True)
    nrd_p.add_argument("--ssh-host", default=None)
    nrd_p.add_argument("--ssh-user", default=None)
    nrd_p.add_argument("--ssh-key", default=None)
    nrd_p.add_argument("--ssh-port", type=int, default=22)
    nrd_p.add_argument("--local", action="store_true")
    nrs_p = node_relay_sub.add_parser("status", help="Show a node's relay settings")
    nrs_p.add_argument("--name", "-n", required=True)

    job_p = node_sub.add_parser("job", help="Async jobs on nodes")
    # Dedicated dest: sharing "action" with node_sub made `cm node job start`
    # look up "start" in the node dispatch table (which only knows "job"),
    # so the command printed node help instead of starting a job.
    job_sub = job_p.add_subparsers(dest="job_action")
    js_p = job_sub.add_parser("start", help="Start async job")
    js_p.add_argument("--name", "-n", required=True)
    js_p.add_argument("command")
    js_p.add_argument("--timeout", "-t", type=int, default=300)
    jc_p = job_sub.add_parser("status", help="Check job status")
    jc_p.add_argument("--name", "-n", required=True)
    jc_p.add_argument("--job-id", "-j", required=True)
    jl_p = job_sub.add_parser("list", help="List jobs")
    jl_p.add_argument("--name", "-n", required=True)
    jk_p = job_sub.add_parser("kill", help="Kill a job")
    jk_p.add_argument("--name", "-n", required=True)
    jk_p.add_argument("--job-id", "-j", required=True)

    relay = subparsers.add_parser("relay", help="Manage relay servers")
    relay_sub = relay.add_subparsers(dest="action")
    relay_init_p = relay_sub.add_parser(
        "init", help="Create relay config, admin key, and certificate"
    )
    relay_init_p.add_argument("--url", default=None)
    relay_init_p.add_argument("--config", default=None)
    # Relay servers are public-facing ingress endpoints by design; auth is HMAC-gated.
    relay_init_p.add_argument("--bind", default="0.0.0.0")  # nosec B104
    relay_init_p.add_argument("--port", type=int, default=DEFAULT_RELAY_PORT)
    relay_init_p.add_argument("--tls-cert", default=None)
    relay_init_p.add_argument("--tls-key", default=None)
    relay_init_p.add_argument("--force", action="store_true")
    relay_add_p = relay_sub.add_parser("add", help="Trust a relay on this controller")
    relay_add_p.add_argument("--url", required=True)
    relay_add_p.add_argument("--key", required=True)
    relay_add_p.add_argument("--fingerprint", default=None)
    relay_add_p.add_argument("--ca-file", default=None)
    relay_serve_p = relay_sub.add_parser("serve", help="Run a relay server")
    relay_serve_p.add_argument("--config", default=None)
    relay_serve_p.add_argument("--bind", default=None)
    relay_serve_p.add_argument("--port", type=int, default=None)
    relay_status_p = relay_sub.add_parser("status", help="Show relay status")
    relay_status_p.add_argument("--relay", default=None)
    relay_revoke_p = relay_sub.add_parser("revoke", help="Revoke a node's relay token")
    relay_revoke_p.add_argument("--name", "-n", required=True)
    relay_revoke_p.add_argument("--relay", default=None)

    queue_p = subparsers.add_parser("queue", help="Submit and manage resource-aware node jobs")
    queue_sub = queue_p.add_subparsers(dest="action")
    queue_submit = queue_sub.add_parser("submit", help="Run a job on the node with the most free resources")
    queue_submit.add_argument("--timeout", "-t", type=int, default=300)
    queue_submit.add_argument("--priority", "-p", type=int, choices=range(10), default=0,
                              help="Priority from 0 (normal) to 9 (highest)")
    queue_submit.add_argument("--min-cpu-free", type=float, default=0,
                              help="Minimum free CPU percentage required by the job")
    queue_submit.add_argument("--min-ram-free", type=float, default=0,
                              help="Minimum free RAM in GB required by the job")
    queue_submit.add_argument("--min-disk-free", type=float, default=0,
                              help="Minimum free disk in GB required by the job")
    queue_submit.add_argument("--cpu-claim", type=float,
                              help="Expected CPU reservation as a percentage")
    queue_submit.add_argument("--ram-claim", type=float,
                              help="Expected RAM reservation in GB")
    queue_submit.add_argument("--disk-claim", type=float,
                              help="Expected disk reservation in GB")
    queue_submit.add_argument(
        "--idempotent", action="store_true",
        help="Allow one automatic retry if the assigned node becomes unreachable",
    )
    queue_submit.add_argument("job_command")
    queue_status = queue_sub.add_parser("status", help="Refresh and show a queued job")
    queue_status.add_argument("job_id")
    queue_list = queue_sub.add_parser("list", help="List submitted jobs")
    queue_list.add_argument("--refresh", action="store_true", help="Refresh running job statuses from nodes")
    queue_cancel = queue_sub.add_parser("cancel", help="Cancel a running queued job")
    queue_cancel.add_argument("job_id")
    queue_worker = queue_sub.add_parser("worker", help="Process queued jobs as resources become available")
    queue_worker.add_argument("--interval", "-i", type=float, default=5,
                              help="Seconds between scheduling passes")
    queue_worker.add_argument("--once", action="store_true",
                              help="Run one scheduling pass and exit")
    for queue_command in (queue_submit, queue_status, queue_list, queue_cancel, queue_worker):
        queue_command.add_argument(
            "--state-dir",
            help="Shared queue directory for coordinating CloudMesh controllers",
        )

    sl_p = subparsers.add_parser("slice", help="Slice files across servers by resources")
    sl_p.add_argument("--files", "-f", required=True, help="Comma-separated file list")
    sl_p.add_argument("--servers", "-s", help="Comma-separated server list")
    sl_p.add_argument("--execute", "-e", help="Command template with {file} placeholder")

    as_p = subparsers.add_parser("autosync", help="Auto-sync local dir to server")
    as_p.add_argument("--local", "-l", required=True, help="Local directory")
    as_p.add_argument("--to-server", required=True, help="Target server")
    as_p.add_argument("--remote-to", help="Remote destination path")

    bkp = subparsers.add_parser("backup", help="Manage backups")
    bkp.add_argument("--restore", help="Restore from file")

    # === 20 NEW COMMANDS ===
    png = subparsers.add_parser("ping", help="Ping all servers/nodes")
    png.add_argument("--no-nodes", action="store_true", help="Skip nodes")
    png.add_argument("--json", "-j", action="store_true", dest="as_json",
                     help="Output as JSON")

    upt = subparsers.add_parser("uptime", help="Show server uptime")
    upt.add_argument("--name", "-n")

    top_p = subparsers.add_parser("top", help="Top processes by CPU/RAM")
    top_p.add_argument("--name", "-n")
    top_p.add_argument("--limit", "-l", type=int, default=5)
    top_p.add_argument("--sort", "-s", choices=["cpu", "ram"], default="cpu")

    dsk = subparsers.add_parser("disk", help="Detailed disk usage")
    dsk.add_argument("--name", "-n")
    dsk.add_argument("--json", "-j", action="store_true", dest="as_json",
                     help="Output as JSON")

    net = subparsers.add_parser("network", help="Network interfaces")
    net.add_argument("--name", "-n")

    who = subparsers.add_parser("who", help="Logged in users")
    who.add_argument("--name", "-n")

    find = subparsers.add_parser("find", help="Search files on server")
    find.add_argument("--name", "-n", required=True)
    find.add_argument("--path", "-p", default="/")
    find.add_argument("pattern")

    lgs = subparsers.add_parser("logs", help="Recent server logs")
    lgs.add_argument("--name", "-n", required=True)
    lgs.add_argument("--file", "-f", default=None, help="Log file to read (default: the server profile's log paths)")
    lgs.add_argument("--lines", "-l", type=int, default=20)

    exp = subparsers.add_parser("export", help="Export config")
    exp.add_argument("--file", "-f", default="cloudmesh_config.json")

    imp = subparsers.add_parser("import", help="Import config")
    imp.add_argument("--file", "-f", required=True)

    enc = subparsers.add_parser("encrypt", help="Encrypt a file")
    enc.add_argument("file")

    dec = subparsers.add_parser("decrypt", help="Decrypt a file")
    dec.add_argument("file")
    dec.add_argument("--key", "-k", required=True)

    spd = subparsers.add_parser("speed", help="Network speed test")
    spd.add_argument("--name", "-n")
    spd.add_argument("--target", "-t", default="8.8.8.8")
    spd.add_argument("--count", "-c", type=int, default=3)

    scn = subparsers.add_parser("scan", help="Scan subnet for nodes")
    scn.add_argument("subnet")
    scn.add_argument("--port", "-p", type=int, default=9999)

    cln = subparsers.add_parser("cleanup", help="Cleanup old files")
    cln.add_argument("--days", "-d", type=int, default=7)

    rpt = subparsers.add_parser("report", help="Generate usage report")
    rpt.add_argument("--file", "-f")

    als = subparsers.add_parser("alias", help="Manage command aliases")
    als.add_argument("--name", "-n")
    als.add_argument("--cmd", "-c", help="Command to alias")
    als.add_argument("--list", "-l", action="store_true")
    als.add_argument("--remove", "-r")

    ver = subparsers.add_parser("version", help="Show version info")

    doc = subparsers.add_parser("doctor", help="Security & health check")
    doc.add_argument(
        "--fix",
        action="store_true",
        help="Apply safe, backup-first repairs before running the checks",
    )

    upd = subparsers.add_parser("update", help="Update CloudMesh from GitHub")
    upd.add_argument("--yes", "-y", action="store_true", help="Skip confirmation")
    upd.add_argument(
        "--git", action="store_true",
        help="Force the git path (fetch + pull) instead of auto-detecting",
    )
    upd.add_argument(
        "--pip", action="store_true",
        help="Force pip instead of git",
    )

    sts = subparsers.add_parser("status", help="Quick status of all servers")
    sts.add_argument("--json", "-j", action="store_true", dest="as_json", help="Output as JSON")

    exec_p = subparsers.add_parser("exec", help="Execute command on nodes")
    exec_p.add_argument("command", help="Command to execute")
    exec_p.add_argument("--name", "-n", help="Target node name")
    exec_p.add_argument("--nodes", help="Comma-separated node names")
    exec_p.add_argument("--all", dest="all_nodes", action="store_true", help="Execute on all nodes")
    exec_p.add_argument("--json", "-j", action="store_true", dest="as_json", help="Output as JSON")

    watch_p = subparsers.add_parser("watch", help="Real-time monitoring dashboard")
    watch_p.add_argument("--interval", "-i", type=int, default=3, help="Refresh interval in seconds")

    keys_p = subparsers.add_parser("keys", help="SSH key management")
    keys_sub = keys_p.add_subparsers(dest="action")
    kgen = keys_sub.add_parser("generate", help="Generate SSH key pair")
    kgen.add_argument("--name", "-n", help="Key name")
    kgen.add_argument("--bits", "-b", type=int, help="Key bits (256 for ed25519, 4096 for rsa)")
    kgen.add_argument("--passphrase", "-p", default="", help="Key passphrase")
    kgen.add_argument("--force", "-f", action="store_true", help="Overwrite existing key")
    keys_sub.add_parser("list", help="List SSH keys")
    ksh = keys_sub.add_parser("show", help="Show public key")
    ksh.add_argument("pub_file", help="Path to public key file")
    kdep = keys_sub.add_parser("deploy", help="Deploy public key to servers")
    kdep.add_argument("pub_file", help="Path to public key file")
    kdep.add_argument("--server", "-s", help="Target server (all if omitted)")
    krm = keys_sub.add_parser("remove-managed", help="Remove managed key entry")
    krm.add_argument("--name", "-n", required=True, help="Managed key name")

    cfg_p = subparsers.add_parser("config", help="Configuration management")
    cfg_sub = cfg_p.add_subparsers(dest="action")
    cfg_sub.add_parser("list", help="List all config files")
    cfg_exp = cfg_sub.add_parser("export", help="Export all config to directory")
    cfg_exp.add_argument("--output", "-o", help="Output directory")
    cfg_imp = cfg_sub.add_parser("import", help="Import config from directory")
    cfg_imp.add_argument("source", help="Source directory")
    cfg_shw = cfg_sub.add_parser("show", help="Show config file contents")
    cfg_shw.add_argument("name", help="Config name (use 'config list' to see names)")

    comp_p = subparsers.add_parser("completions", help="Generate shell completions")
    comp_p.add_argument("--shell", "-s", choices=["bash", "zsh", "powershell"], default="bash", help="Shell type")
    comp_p.add_argument("--output", "-o", help="Output file path")

    # === 10 ADVANCED KILLER FEATURES ===
    dsc = subparsers.add_parser("discover", help="Auto-discover nodes on network")
    dsc.add_argument("subnet", help="Subnet to scan (e.g. 192.168.1)")
    dsc.add_argument("--port", "-p", type=int, default=9999)
    dsc.add_argument("--timeout", "-t", type=float, default=0.3)

    bch = subparsers.add_parser("bench", help="Benchmark server performance")
    bch.add_argument("--server", "-s", help="Server to benchmark (local if omitted)")

    sch = subparsers.add_parser("schedule", help="Schedule recurring commands")
    sch_sub = sch.add_subparsers(dest="action")
    sa = sch_sub.add_parser("add", help="Add schedule")
    sa.add_argument("--name", "-n", required=True)
    sa.add_argument("sch_cmd")
    sa.add_argument("--interval", "-i", type=int, default=3600)
    sa.add_argument("--server", "-s")
    sr = sch_sub.add_parser("remove", help="Remove schedule")
    sr.add_argument("--name", "-n", required=True)
    sch_sub.add_parser("list", help="List schedules")
    st = sch_sub.add_parser("toggle", help="Toggle schedule")
    st.add_argument("--name", "-n", required=True)

    ntf = subparsers.add_parser("notify", help="Telegram/Discord notifications")
    ntf_sub = ntf.add_subparsers(dest="action")
    nt = ntf_sub.add_parser("setup-telegram", help="Setup Telegram bot")
    nt.add_argument("--token", required=True)
    nt.add_argument("--chat-id", required=True)
    nd = ntf_sub.add_parser("setup-discord", help="Setup Discord webhook")
    nd.add_argument("--webhook", required=True)
    ns = ntf_sub.add_parser("send", help="Send notification")
    ns.add_argument("message")
    ntf_sub.add_parser("status", help="Notification status")

    api_p = subparsers.add_parser("api", help="Start REST API server")
    api_p.add_argument("--port", "-p", type=int, default=8080)
    api_p.add_argument(
        "--enable-exec",
        action="store_true",
        help="Enable /api/exec (disabled by default)",
    )
    api_p.add_argument(
        "--allow-command",
        action="append",
        default=[],
        metavar="COMMAND",
        help="Allow only this exact /api/exec command (repeatable; requires --enable-exec)",
    )
    api_p.add_argument(
        "--api-key-file",
        help="Read the API key from an owner-only file instead of printing a per-run key",
    )

    # === v1.2.0 NEW COMMANDS ===

    panic_p = subparsers.add_parser("panic", help="Emergency: rotate all keys")
    panic_p.add_argument("--dry-run", action="store_true", help="Preview without changes")
    panic_sub = panic_p.add_subparsers(dest="panic_action")
    panic_sub.add_parser("setup", help="Split panic key into 3 Shamir shares")
    panic_exec = panic_sub.add_parser("execute", help="Execute panic with 2-of-3 shares")
    panic_exec.add_argument("--share", "-s", type=int, nargs="+", required=True, help="Share IDs to use (need >= 2)")
    panic_sub.add_parser("shares", help="Show current share status")
    panic_sub.add_parser("rotate", help="Rotate keys on all remote nodes")
    panic_sub.add_parser("retry-pending", help="Retry rotations that failed (nodes were offline)")

    tw_p = subparsers.add_parser("tripwire", help="Tripwire key management")
    tw_sub = tw_p.add_subparsers(dest="tripwire_action")
    tw_plant = tw_sub.add_parser("plant", help="Plant a tripwire key")
    tw_plant.add_argument("--node", "-n", required=True, help="Tripwire name")
    tw_plant.add_argument("--host", "-H", required=True, help="Fake host IP")
    tw_plant.add_argument("-p", dest="port", type=int, default=9999)
    tw_sub.add_parser("list", help="List planted tripwires")
    tw_rm = tw_sub.add_parser("remove", help="Remove a tripwire")
    tw_rm.add_argument("--node", "-n", required=True)
    tw_sub.add_parser("check", help="Check if any tripwire was triggered")

    tw_alias = subparsers.add_parser("tw", help="[alias] Tripwire key management")
    tw_alias_sub = tw_alias.add_subparsers(dest="tripwire_action")
    tw_alias_sub.add_parser("plant", help="Plant a tripwire key")
    tw_alias_sub.add_parser("list", help="List planted tripwires")
    tw_alias_sub.add_parser("remove", help="Remove a tripwire")
    tw_alias_sub.add_parser("check", help="Check if any tripwire was triggered")

    triw_alias = subparsers.add_parser("triw", help="[alias] Tripwire key management")
    triw_alias_sub = triw_alias.add_subparsers(dest="tripwire_action")
    triw_alias_sub.add_parser("plant", help="Plant a tripwire key")
    triw_alias_sub.add_parser("list", help="List planted tripwires")
    triw_alias_sub.add_parser("remove", help="Remove a tripwire")
    triw_alias_sub.add_parser("check", help="Check if any tripwire was triggered")

    wea = subparsers.add_parser("weather", help="Resource weather forecast")
    wea.add_argument("--server", "-s", help="Show forecast for specific server")
    wea.add_argument("--hour", "-H", type=int, help="Predict for specific hour (0-23)")
    wea.add_argument("--learn", action="store_true", help="Record current resource snapshot")
    wea.add_argument("--clear", nargs="?", const="all", help="Clear weather data")

    trust_p = subparsers.add_parser("trust", help="Distributed trust status")
    trust_p.add_argument("--scan", action="store_true", help="Scan all nodes and evaluate trust")

    job_cp = job_sub.add_parser("checkpoint", help="Checkpoint a running job")
    job_cp.add_argument("--name", "-n", required=True)
    job_cp.add_argument("--job-id", "-j", required=True)

    job_rc = job_sub.add_parser("recover", help="Show/recover jobs from failed nodes")
    job_rc.add_argument("--relaunch", action="store_true", help="Auto-relaunch recoverable jobs")
    job_rc.add_argument("--target", "-t", help="Target node for recovery")

    job_cp2 = job_sub.add_parser("checkpoints", help="List all job checkpoints")

    prf = subparsers.add_parser("profile", help="Config profiles")
    prf_sub = prf.add_subparsers(dest="action")
    prf_sub.add_parser("list", help="List profiles")
    ps = prf_sub.add_parser("save", help="Save current config")
    ps.add_argument("--name", "-n", required=True)
    pl = prf_sub.add_parser("load", help="Load profile")
    pl.add_argument("--name", "-n", required=True)
    pd = prf_sub.add_parser("delete", help="Delete profile")
    pd.add_argument("--name", "-n", required=True)

    aud = subparsers.add_parser("audit", help="Security audit on servers")
    aud.add_argument("--name", "-n")

    ssh_p = subparsers.add_parser("ssh", help="Quick SSH command")
    ssh_p.add_argument("--name", "-n")
    ssh_p.add_argument("--host", "-H")
    ssh_p.add_argument("--user", "-u", default="root")
    ssh_p.add_argument("--port", "-p", type=int, default=22)

    tpl = subparsers.add_parser("template", help="Command templates")
    tpl_sub = tpl.add_subparsers(dest="action")
    tpa = tpl_sub.add_parser("add", help="Add template")
    tpa.add_argument("--name", "-n", required=True)
    tpa.add_argument("tmpl_cmd")
    tpa.add_argument("--desc", "-d", default="")
    tpl_sub.add_parser("list", help="List templates")
    tpr = tpl_sub.add_parser("run", help="Run template")
    tpr.add_argument("--name", "-n", required=True)
    tpr.add_argument("--params", "-p", help="key=value,key=value")
    tprm = tpl_sub.add_parser("remove", help="Remove template")
    tprm.add_argument("--name", "-n", required=True)

    mp = subparsers.add_parser("map", help="Show network map")

    docker_p = subparsers.add_parser("docker", help="Docker management")
    docker_sub = docker_p.add_subparsers(dest="action")
    docker_sub.add_parser("list-servers", help="List servers with Docker")
    dc = docker_sub.add_parser("containers", help="List containers")
    dc.add_argument("--server", "-s")
    dco = docker_sub.add_parser("compose", help="Run docker-compose")
    dco.add_argument("path")
    dco.add_argument("--server", "-s")
    dco.add_argument("--action", "-a", dest="compose_action", default="up")
    dds = docker_sub.add_parser("stats", help="Container stats")
    dds.add_argument("--server", "-s")
    ddi = docker_sub.add_parser("images", help="List images")
    ddi.add_argument("--server", "-s")
    ddp = docker_sub.add_parser("pull", help="Pull image")
    ddp.add_argument("image")
    ddp.add_argument("--server", "-s")
    ddx = docker_sub.add_parser("exec", help="Exec in container")
    ddx.add_argument("container")
    ddx.add_argument("cmd")
    ddx.add_argument("--server", "-s")
    ddl = docker_sub.add_parser("logs", help="Container logs")
    ddl.add_argument("container")
    ddl.add_argument("--server", "-s")
    ddl.add_argument("--lines", "-n", type=int, default=50)
    ddcl = docker_sub.add_parser("cleanup", help="Cleanup Docker")
    ddcl.add_argument("--server", "-s")
    ddpr = docker_sub.add_parser("prune", help="Prune everything")
    ddpr.add_argument("--server", "-s")

    fw_p = subparsers.add_parser("firewall", help="Firewall management")
    fw_sub = fw_p.add_subparsers(dest="action")
    fw_sub.add_parser("list-rules", help="List rules")
    fw_add = fw_sub.add_parser("add-rule", help="Add rule")
    fw_add.add_argument("--port", "-p", required=True, type=int)
    fw_add.add_argument("--proto", default="tcp")
    fw_add.add_argument("--action", "-a", dest="rule_action", default="allow")
    fw_add.add_argument("--server", "-s")
    fwr = fw_sub.add_parser("remove-rule", help="Remove rule")
    fwr.add_argument("--port", "-p", required=True, type=int)
    fwr.add_argument("--proto", default="tcp")
    fwr.add_argument("--server", "-s")
    fw_sub.add_parser("status", help="Firewall status")
    fw_status = fw_sub.add_parser("check-port", help="Check if port open")
    fw_status.add_argument("--port", "-p", required=True, type=int)
    fw_status.add_argument("--server", "-s")
    fwb = fw_sub.add_parser("backup", help="Backup rules")
    fwb.add_argument("--server", "-s")
    fwb.add_argument("--output", "-o", default="firewall_backup.json")
    fwl = fw_sub.add_parser("load", help="Load rules from file")
    fwl.add_argument("file")
    fwl.add_argument("--server", "-s")

    ssl_p = subparsers.add_parser("ssl", help="SSL certificate monitor")
    ssl_sub = ssl_p.add_subparsers(dest="action")
    sslc = ssl_sub.add_parser("check", help="Check certificate")
    sslc.add_argument("domain")
    sslc.add_argument("--port", "-p", type=int, default=443)
    ssl_sub.add_parser("check-all", help="Check all domains")
    ssld = ssl_sub.add_parser("domains", help="List domains")
    ssla = ssl_sub.add_parser("add", help="Add domain")
    ssla.add_argument("domain")
    ssla.add_argument("--port", "-p", type=int, default=443)
    sslr = ssl_sub.add_parser("remove", help="Remove domain")
    sslr.add_argument("domain")
    ssl_sub.add_parser("history", help="Expiry history")
    ssl_sub.add_parser("renew-check", help="Check renewal status")

    log_p = subparsers.add_parser("logagg", help="Log aggregation")
    log_sub = log_p.add_subparsers(dest="action")
    log_src = log_sub.add_parser("add-source", help="Add log source")
    log_src.add_argument("--server", "-s")
    log_src.add_argument("--path", required=True)
    log_src.add_argument("--tag", "-t", default="default")
    log_sub.add_parser("sources", help="List sources")
    logs = log_sub.add_parser("search", help="Search logs")
    logs.add_argument("--pattern", "-p", required=True)
    logs.add_argument("--source", "-s")
    logs.add_argument("--since", default="1h")
    logs.add_argument("--limit", "-n", type=int, default=50)
    logf = log_sub.add_parser("filter", help="Filter logs")
    logf.add_argument("--source", "-s")
    logf.add_argument("--level", "-l", choices=["error", "warn", "info", "debug"])
    logf.add_argument("--since", default="1h")
    logf.add_argument("--limit", "-n", type=int, default=50)
    logsub = log_sub.add_parser("subscribe", help="Tail logs live")
    logsub.add_argument("--source", "-s")
    logsub.add_argument("--filter", "-f")
    logsub.add_argument("--interval", "-i", type=int, default=2)
    log_sub.add_parser("stats", help="Log statistics")
    logcl = log_sub.add_parser("clear", help="Clear log index")
    logcl.add_argument("--source", "-s")

    rh_p = subparsers.add_parser("reshistory", help="Resource history")
    rh_sub = rh_p.add_subparsers(dest="action")
    rh_sub.add_parser("snapshot", help="Take snapshot")
    rhs = rh_sub.add_parser("show", help="Show history")
    rhs.add_argument("server")
    rhs.add_argument("--metric", "-m")
    rhs.add_argument("--limit", "-n", type=int, default=20)
    rhsum = rh_sub.add_parser("summary", help="Summary")
    rhsum.add_argument("server")
    rhcl = rh_sub.add_parser("clear", help="Clear history")
    rhcl.add_argument("--server", "-s")
    rh_auto = rh_sub.add_parser("auto", help="Auto-record in background")
    rh_auto_sub = rh_auto.add_subparsers(dest="auto_action")
    rh_auto_start = rh_auto_sub.add_parser("start", help="Start background recording")
    rh_auto_start.add_argument("--interval", "-i", type=int, default=60, help="Seconds between snapshots")
    rh_auto_sub.add_parser("stop", help="Stop background recording")
    rh_auto_sub.add_parser("status", help="Check auto-recording status")

    plg_p = subparsers.add_parser("plugins", help="Custom plugins")
    plg_sub = plg_p.add_subparsers(dest="action")
    plg_sub.add_parser("list", help="List plugins")
    plga = plg_sub.add_parser("add", help="Add plugin")
    plga.add_argument("--name", "-n", required=True)
    plga.add_argument("--command", "-c", required=True)
    plga.add_argument("--desc", "-d", default="")
    plga.add_argument("--targets", "-t", default="all")
    plgr = plg_sub.add_parser("remove", help="Remove plugin")
    plgr.add_argument("--name", "-n", required=True)
    plgrun = plg_sub.add_parser("run", help="Run plugin")
    plgrun.add_argument("--name", "-n", required=True)
    plgrun.add_argument("--server", "-s")
    plgi = plg_sub.add_parser("import", help="Import plugins")
    plgi.add_argument("file")
    plge = plg_sub.add_parser("export", help="Export plugin")
    plge.add_argument("--name", "-n", required=True)
    plge.add_argument("--output", "-o")

    acl_p = subparsers.add_parser("acl", help="Multi-user ACL")
    acl_sub = acl_p.add_subparsers(dest="action")
    acl_sub.add_parser("users", help="List users")
    aclu = acl_sub.add_parser("add-user", help="Add user")
    aclu.add_argument("--username", "-u", required=True)
    aclu.add_argument("--password", "-p", required=True)
    aclu.add_argument("--role", "-r", default="viewer")
    aclrm = acl_sub.add_parser("remove-user", help="Remove user")
    aclrm.add_argument("--username", "-u", required=True)
    aclsr = acl_sub.add_parser("set-role", help="Set role")
    aclsr.add_argument("--username", "-u", required=True)
    aclsr.add_argument("--role", "-r", required=True)
    aclen = acl_sub.add_parser("enable", help="Enable user")
    aclen.add_argument("--username", "-u", required=True)
    acldi = acl_sub.add_parser("disable", help="Disable user")
    acldi.add_argument("--username", "-u", required=True)
    acl_sub.add_parser("roles", help="List roles")
    aclar = acl_sub.add_parser("add-role", help="Add role")
    aclar.add_argument("--name", "-n", required=True)
    aclar.add_argument("--perms", required=True, help="comma-separated")
    aclrr = acl_sub.add_parser("remove-role", help="Remove role")
    aclrr.add_argument("--name", "-n", required=True)

    wh_p = subparsers.add_parser("webhooks", help="Webhook integrations")
    wh_sub = wh_p.add_subparsers(dest="action")
    wh_sub.add_parser("list", help="List webhooks")
    wha = wh_sub.add_parser("add", help="Add webhook")
    wha.add_argument("--name", "-n", required=True)
    wha.add_argument("--url", required=True)
    wha.add_argument("--type", "-t", default="custom", choices=["discord", "slack", "telegram", "custom"])
    wha.add_argument("--events", "-e", default="alert,error")
    whr = wh_sub.add_parser("remove", help="Remove webhook")
    whr.add_argument("--name", "-n", required=True)
    wht = wh_sub.add_parser("test", help="Test webhook")
    wht.add_argument("--name", "-n", required=True)
    wh_sub.add_parser("log", help="Webhook log")
    whs = wh_sub.add_parser("send", help="Send custom message")
    whs.add_argument("--name", "-n")
    whs.add_argument("message")
    whs.add_argument("--event", "-e", default="alert")
    wh_sub.add_parser("enable-all", help="Enable all webhooks")
    wh_sub.add_parser("disable-all", help="Disable all webhooks")

    wt_p = subparsers.add_parser("watcher", help="Process watcher")
    wt_sub = wt_p.add_subparsers(dest="action")
    wt_list = wt_sub.add_parser("list", help="List watchers")
    wta = wt_sub.add_parser("add", help="Add watcher")
    wta.add_argument("--name", "-n", required=True)
    wta.add_argument("--process", required=True)
    wta.add_argument("--server", "-s")
    wta.add_argument("--alert-on", default="stop", choices=["stop", "start"])
    wtr = wt_sub.add_parser("remove", help="Remove watcher")
    wtr.add_argument("--name", "-n", required=True)
    wtc = wt_sub.add_parser("check", help="Check all watchers")
    wts = wt_sub.add_parser("check-status", help="Check process on server")
    wts.add_argument("--server", "-s", required=True)
    wts.add_argument("--process", required=True)
    wt_sub.add_parser("alerts", help="Watcher alerts")

    tun_p = subparsers.add_parser("tunnel", help="SSH tunnel manager")
    tun_sub = tun_p.add_subparsers(dest="action")
    tun_sub.add_parser("list", help="List tunnels")
    tuna = tun_sub.add_parser("add", help="Add tunnel")
    tuna.add_argument("--name", "-n", required=True)
    tuna.add_argument("--host", required=True)
    tuna.add_argument("--user", "-u", default="root")
    tuna.add_argument("--local-port", "-l", type=int, required=True)
    tuna.add_argument("--remote-host", default="127.0.0.1")
    tuna.add_argument("--remote-port", "-r", type=int, required=True)
    tuna.add_argument("--key", "-k")
    tunr = tun_sub.add_parser("remove", help="Remove tunnel")
    tunr.add_argument("--name", "-n", required=True)
    tunstart = tun_sub.add_parser("start", help="Start tunnel")
    tunstart.add_argument("--name", "-n", required=True)
    tunstop = tun_sub.add_parser("stop", help="Stop tunnel")
    tunstop.add_argument("--name", "-n", required=True)
    tun_sub.add_parser("stop-all", help="Stop all tunnels")
    tun_sub.add_parser("status", help="Tunnel status")
    tunq = tun_sub.add_parser("quick", help="Quick tunnel")
    tunq.add_argument("--host", required=True)
    tunq.add_argument("--user", "-u", default="root")
    tunq.add_argument("--local-port", "-l", type=int, required=True)
    tunq.add_argument("--remote-port", "-r", type=int, required=True)
    tunq.add_argument("--key", "-k")

    db_p = subparsers.add_parser("database", help="Database manager")
    db_sub = db_p.add_subparsers(dest="action")
    dbl = db_sub.add_parser("list", help="List databases")
    dbl.add_argument("--server", "-s", required=True)
    dbl.add_argument("--type", "-t", default="mysql", choices=["mysql", "postgres"])
    dbl.add_argument("--host", default="127.0.0.1")
    dbl.add_argument("--port", "-p", type=int)
    dbl.add_argument("--user", "-u", default="root")
    dbl.add_argument("--password", "-P", default="")
    dbs = db_sub.add_parser("status", help="Database status")
    dbs.add_argument("--server", "-s", required=True)
    dbs.add_argument("--type", "-t", default="mysql")
    dbs.add_argument("--host", default="127.0.0.1")
    dbs.add_argument("--port", "-p", type=int)
    dbs.add_argument("--user", "-u", default="root")
    dbs.add_argument("--password", "-P", default="")
    dbq = db_sub.add_parser("query", help="Run query")
    dbq.add_argument("--server", "-s", required=True)
    dbq.add_argument("sql")
    dbq.add_argument("--database", "-d", default="mysql")
    dbq.add_argument("--type", "-t", default="mysql")
    dbq.add_argument("--host", default="127.0.0.1")
    dbq.add_argument("--port", "-p", type=int)
    dbq.add_argument("--user", "-u", default="root")
    dbq.add_argument("--password", "-P", default="")
    dbb = db_sub.add_parser("backup", help="Backup database")
    dbb.add_argument("--server", "-s", required=True)
    dbb.add_argument("--database", "-d", required=True)
    dbb.add_argument("--path", default="/tmp")  # nosec B108 -- argparse default for a remote destination, not a local temp file
    dbb.add_argument("--type", "-t", default="mysql")
    dbb.add_argument("--host", default="127.0.0.1")
    dbb.add_argument("--port", "-p", type=int)
    dbb.add_argument("--user", "-u", default="root")
    dbb.add_argument("--password", "-P", default="")

    mig_p = subparsers.add_parser("migrate", help="Migrate JSON data to SQLite backend")
    mig_p.add_argument("--dry-run", action="store_true", help="Preview without writing")
    mig_p.add_argument("--verify", action="store_true", help="Compare JSON vs SQLite without writing")
    mig_p.add_argument("--base-dir", help="Base directory holding JSON data")

    sto_p = subparsers.add_parser("storage", help="SQLite backend backups")
    sto_sub = sto_p.add_subparsers(dest="action")
    sto_sub.add_parser("backup", help="Create a SQLite backup")
    sto_sub.add_parser("list", help="List SQLite backups")
    sto_res = sto_sub.add_parser("restore", help="Restore SQLite backup")
    sto_res.add_argument("path", help="Backup file or name inside backups/")

    drf_p = subparsers.add_parser("drift", help="Detect configuration drift")
    drf_sub = drf_p.add_subparsers(dest="action")
    drf_sub.add_parser("snapshot", help="Record drift baseline")
    drf_sub.add_parser("check", help="Compare live state with baseline")
    drf_sub.add_parser("list", help="Show baseline summary")
    drf_sub.add_parser("clear", help="Remove baseline")

    dia_p = subparsers.add_parser("diagnose", help="Smart health diagnostics")
    dia_p.add_argument("--name", "-n", help="Diagnose a single server")
    dia_p.add_argument("--json", dest="as_json", action="store_true", help="Output as JSON")

    # The alias block below rebinds several of these local names, so hold the
    # canonical parsers first; _alias_of clones from them.
    canonical_parsers = {
        "monitor": mon,
        "dashboard": dash,
        "transfer": trn,
        "logs": lgs,
        "uptime": upt,
        "disk": dsk,
        "network": net,
        "decrypt": dec,
    }

    _alias_of(subparsers, canonical_parsers["monitor"], "mon", "[alias] Monitor resources")
    _alias_of(subparsers, canonical_parsers["dashboard"], "dash", "[alias] Live dashboard")

    ls = subparsers.add_parser("ls", help="[alias] List servers")
    ls.add_argument("--name", "-n")

    add_alias = subparsers.add_parser("add", help="[alias] Add server")
    add_alias.add_argument("--name", "-n", required=True)
    add_alias.add_argument("--host", "-H", required=True)
    add_alias.add_argument("--user", "-u", required=True)
    add_alias.add_argument("--port", "-p", type=int, default=22)
    add_alias.add_argument("--key", "-k")
    add_alias.add_argument("--password")

    rm_alias = subparsers.add_parser("rm", help="[alias] Remove server")
    rm_alias.add_argument("--name", "-n", required=True)

    rm_node = subparsers.add_parser("rmnode", help="[alias] Remove node")
    rm_node.add_argument("--name", "-n", required=True)

    test_alias = subparsers.add_parser("test", help="Test a server connection or run the project test suite")
    test_alias.add_argument("--name", "-n")
    test_alias.add_argument("--suite", action="store_true",
                            help="Run the complete CloudMesh test suite")
    test_alias.add_argument("--coverage", action="store_true",
                            help="Include a coverage report (requires --suite)")

    info_alias = subparsers.add_parser("info", help="[alias] Server info")
    info_alias.add_argument("--name", "-n")

    up = _alias_of(subparsers, canonical_parsers["uptime"], "up", "[alias] Show uptime")

    df = _alias_of(subparsers, canonical_parsers["disk"], "df", "[alias] Disk usage")

    log_alias = _alias_of(subparsers, canonical_parsers["logs"], "log", "[alias] System logs")

    net = _alias_of(subparsers, canonical_parsers["network"], "net", "[alias] Network info")

    cp = _alias_of(subparsers, canonical_parsers["transfer"], "cp", "[alias] Transfer file")

    enc_alias = subparsers.add_parser("enc", help="[alias] Encrypt file")
    enc_alias.add_argument("file")

    dec_alias = _alias_of(subparsers, canonical_parsers["decrypt"], "dec", "[alias] Decrypt file")

    exp = subparsers.add_parser("exp", help="[alias] Export config")
    exp.add_argument("--file", "-f", default="cloudmesh_export.json")

    imp = subparsers.add_parser("imp", help="[alias] Import config")
    imp.add_argument("--file", "-f", required=True)

    js = subparsers.add_parser("js", help="[alias] Start async job")
    js.add_argument("--name", "-n", required=True)
    js.add_argument("job_cmd")
    js.add_argument("--timeout", "-t", type=int, default=300)

    monnode = subparsers.add_parser("monnode", help="[alias] Monitor node")
    monnode.add_argument("--name", "-n")

    gpunode = subparsers.add_parser("gpunode", help="[alias] GPU on node")
    gpunode.add_argument("--name", "-n")

    installnode = subparsers.add_parser("nodeinstall", help="[alias] Install node")
    installnode.add_argument("--host", "-H", required=True)
    installnode.add_argument("--user", "-u", default="root")
    installnode.add_argument("--key", "-k")

    dcls = subparsers.add_parser("dcls", help="[alias] Docker containers")
    dcls.add_argument("--server", "-s")

    dcstats = subparsers.add_parser("dcstats", help="[alias] Docker stats")
    dcstats.add_argument("--server", "-s")

    dcexec = subparsers.add_parser("dcexec", help="[alias] Docker exec")
    dcexec.add_argument("container")
    dcexec.add_argument("dc_cmd")
    dcexec.add_argument("--server", "-s")

    dclogs = subparsers.add_parser("dclogs", help="[alias] Docker logs")
    dclogs.add_argument("container")
    dclogs.add_argument("--server", "-s")
    dclogs.add_argument("--lines", "-n", type=int, default=50)

    fw = subparsers.add_parser("fw", help="[alias] Firewall status")

    fwadd = subparsers.add_parser("fwadd", help="[alias] Add firewall rule")
    fwadd.add_argument("--port", "-p", required=True, type=int)
    fwadd.add_argument("--proto", default="tcp")
    fwadd.add_argument("--action", "-a", dest="rule_action", default="allow")
    fwadd.add_argument("--server", "-s")

    sslchk = subparsers.add_parser("sslchk", help="[alias] Check SSL")
    sslchk.add_argument("domain")
    sslchk.add_argument("--port", "-p", type=int, default=443)

    sslall = subparsers.add_parser("sslall", help="[alias] Check all SSL")

    logsearch = subparsers.add_parser("logsearch", help="[alias] Search logs")
    logsearch.add_argument("--pattern", "-p", required=True)
    logsearch.add_argument("--source", "-s")
    logsearch.add_argument("--since", default="1h")
    logsearch.add_argument("--limit", "-n", type=int, default=50)

    pluginrun = subparsers.add_parser("pluginrun", help="[alias] Run plugin")
    pluginrun.add_argument("--name", "-n", required=True)
    pluginrun.add_argument("--server", "-s")

    whsend = subparsers.add_parser("whsend", help="[alias] Send webhook")
    whsend.add_argument("--name", "-n")
    whsend.add_argument("message")
    whsend.add_argument("--event", "-e", default="alert")

    wtchk = subparsers.add_parser("wtchk", help="[alias] Check watchers")

    tunadd = subparsers.add_parser("tunadd", help="[alias] Add tunnel")
    tunadd.add_argument("--name", "-n", required=True)
    tunadd.add_argument("--host", required=True)
    tunadd.add_argument("--user", "-u", default="root")
    tunadd.add_argument("--local-port", "-l", type=int, required=True)
    tunadd.add_argument("--remote-port", "-r", type=int, required=True)
    tunadd.add_argument("--key", "-k")

    tunstart = subparsers.add_parser("tunstart", help="[alias] Start tunnel")
    tunstart.add_argument("--name", "-n", required=True)

    tunstop = subparsers.add_parser("tunstop", help="[alias] Stop tunnel")
    tunstop.add_argument("--name", "-n", required=True)

    dbq = subparsers.add_parser("dbq", help="[alias] Database query")
    dbq.add_argument("--server", "-s", required=True)
    dbq.add_argument("sql")
    dbq.add_argument("--database", "-d", default="mysql")
    dbq.add_argument("--type", "-t", default="mysql")
    dbq.add_argument("--password", "-P", default="")

    dbbak = subparsers.add_parser("dbbak", help="[alias] Database backup")
    dbbak.add_argument("--server", "-s", required=True)
    dbbak.add_argument("--database", "-d", required=True)
    dbbak.add_argument("--type", "-t", default="mysql")
    dbbak.add_argument("--password", "-P", default="")

    dbstatus = subparsers.add_parser("dbstatus", help="[alias] Database status")
    dbstatus.add_argument("--server", "-s", required=True)
    dbstatus.add_argument("--type", "-t", default="mysql")
    dbstatus.add_argument("--password", "-P", default="")

    aclu = subparsers.add_parser("aclu", help="[alias] List ACL users")
    acladd = subparsers.add_parser("acladd", help="[alias] Add ACL user")
    acladd.add_argument("--username", "-u", required=True)
    acladd.add_argument("--password", "-p", required=True)
    acladd.add_argument("--role", "-r", default="viewer")

    aclrm = subparsers.add_parser("aclrm", help="[alias] Remove ACL user")
    aclrm.add_argument("--username", "-u", required=True)

    parser.help_parsers = {
        "server": srv,
        "node": node,
        "queue": queue_p,
        "relay": relay,
    }
    return parser


def _expand_user_alias(parser, raw_argv):
    """Expand a user-defined `cm alias` token into CLI arguments if matched.

    Built-in subcommands and flags are never overridden, and cyclic alias chains
    are bounded to at most four hops.
    """
    if not raw_argv or raw_argv[0].startswith("-"):
        return None
    known = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and action.choices:
            known.update(action.choices.keys())
    if raw_argv[0] in known:
        return None
    try:
        from cloudmesh.core.storage import StorageManager

        aliases = get_aliases(storage=StorageManager(resolve_base_dir()))
    except Exception:
        return None
    if not isinstance(aliases, dict) or raw_argv[0] not in aliases:
        return None

    current = list(raw_argv)
    seen = set()
    for _ in range(4):
        head = current[0]
        if head in known or head not in aliases or head in seen:
            break
        seen.add(head)
        try:
            tokens = shlex.split(str(aliases[head]))
        except ValueError:
            return None
        if not tokens:
            return None
        if tokens[0] in ("cm", "cloudmesh") and len(tokens) > 1:
            tokens = tokens[1:]
        current = tokens + current[1:]
    return current


def main():
    """Parse process arguments and dispatch the selected CloudMesh command.

    Print help and return when no command is given. Argument parsing may
    raise SystemExit; command handler exceptions propagate.
    """
    parser = build_parser()
    expanded_argv = _expand_user_alias(parser, sys.argv[1:])
    args = parser.parse_args(expanded_argv) if expanded_argv is not None else parser.parse_args()
    if args.cmd_name is None:
        parser.print_help()
        return

    help_parsers = parser.help_parsers
    if args.cmd_name is None:
        parser.print_help()
        return

    cmds = {
        "server": lambda: {
            "add": cmd_server_add, "remove": cmd_server_remove,
            "list": cmd_server_list, "test": cmd_server_test,
            "status": cmd_server_status,
            "info": cmd_node_info,
        }.get(args.action, lambda _a: help_parsers["server"].print_help())(args),
        "node": lambda: {
            "add": cmd_node_add_cloud, "remove": cmd_node_remove,
            "list": cmd_node_list_cloud, "test": cmd_node_test,
            "info": cmd_node_info_cloud, "monitor": cmd_node_monitor,
            "exec": cmd_node_exec, "install": cmd_node_install,
            "dashboard": cmd_node_dashboard,
            "gpu": cmd_node_gpu, "job": cmd_node_job,
            "relay": cmd_node_relay,
            "drain": cmd_node_drain, "undrain": cmd_node_undrain,
            "rotate-key": cmd_node_rotate_key,
            "checkpoint": cmd_job_checkpoint,
            "recover": cmd_job_recover,
            "checkpoints": cmd_job_checkpoints,
        }.get(args.action, lambda _a: help_parsers["node"].print_help())(args),
        "monitor": lambda: cmd_monitor(args),
        "metrics": lambda: cmd_metrics(args),
        "wait": lambda: cmd_wait(args),
        "mon": lambda: cmd_monitor(args),
        "dashboard": lambda: cmd_dashboard(args),
        "dash": lambda: cmd_dashboard(args),
        "run": lambda: cmd_run(args),
        "plan": lambda: cmd_plan(args),
        "transfer": lambda: cmd_transfer(args),
        "cp": lambda: cmd_transfer(args),
        "sync": lambda: cmd_sync(args),
        "history": lambda: cmd_history(args),
        "deploy": lambda: cmd_deploy(args),
        "alerts": lambda: cmd_alerts(args),
        "group": lambda: cmd_groups(args),
        "service": lambda: cmd_service(args),
        "compare": lambda: cmd_compare(args),
        "cmdlog": lambda: cmd_cmdlog(args),
        "slice": lambda: cmd_slice(args),
        "queue": lambda: {
            "submit": cmd_task_queue, "status": cmd_task_queue,
            "list": cmd_task_queue, "cancel": cmd_task_queue,
            "worker": cmd_task_queue,
        }.get(args.action, lambda _a: help_parsers["queue"].print_help())(args),
        "relay": lambda: {
            "init": cmd_relay_init, "add": cmd_relay_add,
            "serve": cmd_relay_serve, "status": cmd_relay_status,
            "revoke": cmd_relay_revoke,
        }.get(args.action, lambda _a: help_parsers["relay"].print_help())(args),
        "autosync": lambda: cmd_autosync(args),
        "interactive": lambda: cmd_interactive(args),
        "backup": lambda: cmd_backup(args),
        "ping": lambda: cmd_ping(args),
        "uptime": lambda: cmd_uptime(args),
        "up": lambda: cmd_uptime(args),
        "top": lambda: cmd_top(args),
        "disk": lambda: cmd_disk(args),
        "df": lambda: cmd_disk(args),
        "network": lambda: cmd_network(args),
        "net": lambda: cmd_network(args),
        "who": lambda: cmd_who(args),
        "find": lambda: cmd_find(args),
        "logs": lambda: cmd_logs(args),
        "log": lambda: cmd_logs(args),
        "export": lambda: cmd_export(args),
        "exp": lambda: cmd_export(args),
        "import": lambda: cmd_import(args),
        "imp": lambda: cmd_import(args),
        "encrypt": lambda: cmd_encrypt(args),
        "enc": lambda: cmd_encrypt(args),
        "decrypt": lambda: cmd_decrypt(args),
        "dec": lambda: cmd_decrypt(args),
        "speed": lambda: cmd_speed(args),
        "scan": lambda: cmd_scan(args),
        "cleanup": lambda: cmd_cleanup(args),
        "report": lambda: cmd_report(args),
        "alias": lambda: cmd_alias(args),
        "version": lambda: cmd_version(args),
        "doctor": lambda: cmd_doctor(args),
        "update": lambda: cmd_update(args),
        "status": lambda: cmd_status(args),
        "exec": lambda: cmd_exec(args),
        "watch": lambda: cmd_watch(args),
        "keys": lambda: cmd_keys(args),
        "config": lambda: cmd_config(args),
        "completions": lambda: cmd_completions(args),
        "discover": lambda: cmd_discover(args),
        "bench": lambda: cmd_bench(args),
        "schedule": lambda: cmd_schedule(args),
        "notify": lambda: cmd_notify(args),
        "api": lambda: cmd_api(args),
        "panic": lambda: cmd_panic(args),
        "tripwire": lambda: cmd_tripwire(args),
        "tw": lambda: cmd_tripwire(args),
        "triw": lambda: cmd_tripwire(args),
        "weather": lambda: cmd_weather(args),
        "trust": lambda: cmd_trust(args),
        "profile": lambda: cmd_profile(args),
        "audit": lambda: cmd_audit(args),
        "ssh": lambda: cmd_ssh(args),
        "template": lambda: cmd_template(args),
        "map": lambda: cmd_map(args),
        "docker": lambda: cmd_docker(args),
        "firewall": lambda: cmd_firewall(args),
        "ssl": lambda: cmd_ssl(args),
        "logagg": lambda: cmd_logagg(args),
        "reshistory": lambda: cmd_reshistory(args),
        "plugins": lambda: cmd_plugins(args),
        "acl": lambda: cmd_acl(args),
        "webhooks": lambda: cmd_webhooks(args),
        "watcher": lambda: cmd_watcher(args),
        "tunnel": lambda: cmd_tunnel(args),
        "database": lambda: cmd_database(args),
        "migrate": lambda: cmd_migrate(args),
        "storage": lambda: cmd_storage(args),
        "drift": lambda: cmd_drift(args),
        "diagnose": lambda: cmd_diagnose(args),
        "ls": lambda: cmd_server_list(args),
        "add": lambda: cmd_server_add(args),
        "rm": lambda: cmd_server_remove(args),
        "rmnode": lambda: cmd_node_remove(args),
        "test": lambda: cmd_test(args),
        "info": lambda: cmd_node_info(args),
        "monnode": lambda: cmd_node_monitor(args),
        "gpunode": lambda: cmd_node_gpu(args),
        "nodeinstall": lambda: cmd_node_install(args),
        "dcls": lambda: _alias_docker(args, "containers"),
        "dcstats": lambda: _alias_docker(args, "stats"),
        "dcexec": lambda: _alias_docker_exec(args),
        "dclogs": lambda: _alias_docker_logs(args),
        "fw": lambda: _alias_firewall(args, "status"),
        "fwadd": lambda: _alias_firewall_add(args),
        "sslchk": lambda: _alias_ssl(args, "check"),
        "sslall": lambda: _alias_ssl(args, "check-all"),
        "logsearch": lambda: _alias_logagg_search(args),
        "pluginrun": lambda: _alias_plugin_run(args),
        "whsend": lambda: _alias_webhook_send(args),
        "wtchk": lambda: _alias_watcher(args, "check"),
        "tunadd": lambda: _alias_tunnel_add(args),
        "tunstart": lambda: _alias_tunnel_start(args),
        "tunstop": lambda: _alias_tunnel_stop(args),
        "dbq": lambda: _alias_db_query(args),
        "dbbak": lambda: _alias_db_backup(args),
        "dbstatus": lambda: _alias_db_status(args),
        "aclu": lambda: _alias_acl(args, "users"),
        "acladd": lambda: _alias_acl_add(args),
        "aclrm": lambda: _alias_acl_rm(args),
    }
    handler = _lookup_handler(cmds, args.cmd_name)
    handler()


if __name__ == "__main__":
    main()
