"""Prometheus metrics export for CloudMesh 5.2.1.

CloudMesh already collects CPU/RAM/disk per server, but external monitoring
systems (Grafana, Alertmanager, Datadog) need a standard scrape format. These
tests pin the new `cm metrics` command: one exposition per target, labels that
identify the server, and values derived from the real metrics rather than
hardcoded samples.
"""

import json
import sys
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as cloudmesh_main


class _Servers:
    def list_servers(self):
        """Return two configured servers."""
        return ["web-1", "web-2"]


class _Monitor:
    def __init__(self, samples):
        """Return canned metrics per server."""
        self.samples = samples

    def get_all_metrics(self, name):
        """Return the sample for one server, or raise if missing."""
        sample = self.samples[name]
        if isinstance(sample, Exception):
            raise sample
        return sample


def _components(monitor, servers=None):
    """Build the component tuple cmd_metrics unpacks."""
    return (None, servers or _Servers(), monitor) + (None,) * 8


def _sample(cpu=12.5, ram_used=3.2, ram_total=16.0, disk_used=30.0, disk_total=100.0):
    """Return a realistic metrics dictionary."""
    return {
        "cpu_percent": cpu,
        "ram": {
            "total_gb": ram_total,
            "used_gb": ram_used,
            "percent": round(ram_used / ram_total * 100, 1),
        },
        "disk": {
            "total_gb": disk_total,
            "used_gb": disk_used,
            "percent": round(disk_used / disk_total * 100, 1),
        },
    }


def test_metrics_emits_prometheus_exposition_format(monkeypatch, capsys):
    """The output must be parseable by a Prometheus scraper."""
    monitor = _Monitor({"web-1": _sample(), "web-2": _sample(cpu=50.0)})
    monkeypatch.setattr(
        cloudmesh_main, "init_components", lambda: _components(monitor)
    )

    cloudmesh_main.cmd_metrics(Namespace(name=None, as_json=False))

    output = capsys.readouterr().out
    assert "# HELP cloudmesh_cpu_percent" in output
    assert "# TYPE cloudmesh_cpu_percent gauge" in output
    assert 'cloudmesh_cpu_percent{server="web-1"} 12.5' in output
    assert 'cloudmesh_cpu_percent{server="web-2"} 50.0' in output
    assert 'cloudmesh_ram_used_gb{server="web-1"} 3.2' in output
    assert 'cloudmesh_disk_used_gb{server="web-1"} 30.0' in output


def test_metrics_supports_a_single_server(monkeypatch, capsys):
    """`-n NAME` limits the exposition to one target."""
    monitor = _Monitor({"web-1": _sample(), "web-2": _sample()})
    monkeypatch.setattr(
        cloudmesh_main, "init_components", lambda: _components(monitor)
    )

    cloudmesh_main.cmd_metrics(Namespace(name="web-2", as_json=False))

    output = capsys.readouterr().out
    assert 'server="web-2"' in output
    assert 'server="web-1"' not in output


def test_metrics_reports_unreachable_servers_as_nan(monkeypatch, capsys):
    """A failed target must not disappear silently from the exposition."""
    monitor = _Monitor({"web-1": _sample(), "web-2": OSError("timeout")})
    monkeypatch.setattr(
        cloudmesh_main, "init_components", lambda: _components(monitor)
    )

    cloudmesh_main.cmd_metrics(Namespace(name=None, as_json=False))

    output = capsys.readouterr().out
    assert 'cloudmesh_cpu_percent{server="web-1"} 12.5' in output
    assert 'cloudmesh_cpu_percent{server="web-2"} NaN' in output


def test_metrics_json_returns_structured_data(monkeypatch, capsys):
    """`--json` keeps the automation contract intact."""
    monitor = _Monitor({"web-1": _sample()})
    monkeypatch.setattr(
        cloudmesh_main, "init_components", lambda: _components(monitor)
    )

    cloudmesh_main.cmd_metrics(Namespace(name=None, as_json=True))

    payload = json.loads(capsys.readouterr().out)
    assert payload["web-1"]["cpu_percent"] == 12.5
    assert payload["web-1"]["ram"]["used_gb"] == 3.2


def test_metrics_parser_exposes_name_and_json():
    """`cm metrics [-n NAME] [--json]` reaches the handler."""
    parser = cloudmesh_main.build_parser()
    args = parser.parse_args(["metrics", "-n", "web-1", "--json"])

    assert args.cmd_name == "metrics"
    assert args.name == "web-1"
    assert args.as_json is True
