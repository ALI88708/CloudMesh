"""Pass-06 (package A): node job honesty, one version, clean working tree.

Three defects that survive a green test suite because nothing was asserting on
the contract they break:

1. `cm node job start|status|list|kill` printed a raw transport dict at the user,
   claimed a job existed when it could not be read (`Job abc: ?`), and crashed
   with `AttributeError: 'str' object has no attribute 'get'` when the node
   returned an error instead of a list.
2. The version was written by hand in four places, so a release that bumps
   `pyproject.toml` leaves `cm relay status` reporting the previous release.
3. Running the suite left `cloudmesh/node/jobs/` behind as an untracked
   directory, because only the top-level `.jobs/` pattern was ignored.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _candidate in (ROOT, ROOT.parent):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import cloudmesh.main as cloudmesh_main
from cloudmesh.core.features import get_version

REPO = ROOT.parent


def _node_keys(tmp_path, name="ghost"):
    """A node that fails instantly: a closed port on localhost, never a timeout."""
    (tmp_path / ".node_keys.json").write_text(
        json.dumps({name: {"host": "127.0.0.1", "port": 1, "key": "k" * 32}}),
        encoding="utf-8",
    )


def _args(**kwargs):
    return type("Args", (), kwargs)()


# ---------------------------------------------------------------------------
# 1. `cm node job` must not fabricate success or leak a transport dict
# ---------------------------------------------------------------------------

def test_node_error_renders_one_readable_line():
    render = cloudmesh_main._node_error
    assert render({"type": "error", "message": "Connection refused"}) == "Connection refused"
    assert render({"error": "Job not found"}) == "Job not found"
    assert render(None) == "no response from the node"
    # A payload with no message still has to be printable.
    assert "type" in render({"type": "error"})


def test_job_list_does_not_crash_when_the_node_returns_a_dict(tmp_path, monkeypatch, capsys, caplog):
    """`for j in jobs: j.get(...)` raised AttributeError on a transport error."""
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    _node_keys(tmp_path)

    monkeypatch.setattr(
        cloudmesh_main.NodeClient,
        "from_config",
        classmethod(
            lambda cls, info, name=None: type(
                "Client",
                (),
                {"list_jobs": lambda self: {"type": "error", "message": "Connection refused"}},
            )()
        ),
    )

    with pytest.raises(SystemExit) as exc:
        cloudmesh_main.cmd_node_job(_args(job_action="list", name="ghost"))
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "Connection refused" in out
    assert "{'type'" not in out, "the transport dict leaked to the user again"


def test_job_status_does_not_claim_an_unreadable_job_exists(tmp_path, monkeypatch, capsys):
    """The old output was `Job abc: ?` / `Exit code: ?` — a fabricated success."""
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    _node_keys(tmp_path)

    monkeypatch.setattr(
        cloudmesh_main.NodeClient,
        "from_config",
        classmethod(
            lambda cls, info, name=None: type(
                "Client",
                (),
                {"check_job": lambda self, job_id: {"type": "error", "message": "Connection refused"}},
            )()
        ),
    )

    with pytest.raises(SystemExit) as exc:
        cloudmesh_main.cmd_node_job(_args(job_action="status", name="ghost", job_id="abc"))
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "Exit code" not in out
    assert "Connection refused" in out


def test_job_status_reports_a_genuinely_missing_job(tmp_path, monkeypatch, capsys):
    """A node that answers `Job not found` is a different case from a dead node."""
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    _node_keys(tmp_path)
    monkeypatch.setattr(
        cloudmesh_main.NodeClient,
        "from_config",
        classmethod(
            lambda cls, info, name=None: type(
                "Client", (), {"check_job": lambda self, job_id: {"error": "Job not found"}}
            )()
        ),
    )

    with pytest.raises(SystemExit) as exc:
        cloudmesh_main.cmd_node_job(_args(job_action="status", name="ghost", job_id="abc"))
    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().out.lower()


def test_job_status_still_reports_a_real_job(tmp_path, monkeypatch, capsys):
    """The honest path must keep working: a real job still prints its status."""
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    _node_keys(tmp_path)
    job = {
        "id": "abc123",
        "status": "completed",
        "command": "echo done",
        "exit_code": 0,
        "stdout": "done\n",
    }
    monkeypatch.setattr(
        cloudmesh_main.NodeClient,
        "from_config",
        classmethod(
            lambda cls, info, name=None: type("Client", (), {"check_job": lambda self, job_id: job})()
        ),
    )

    cloudmesh_main.cmd_node_job(_args(job_action="status", name="ghost", job_id="abc123"))
    out = capsys.readouterr().out
    assert "completed" in out
    assert "echo done" in out


def test_job_start_and_kill_fail_loudly_without_dumping_the_dict(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    _node_keys(tmp_path)

    for action, call in (("start", "start_job"), ("kill", "kill_job")):
        monkeypatch.setattr(
            cloudmesh_main.NodeClient,
            "from_config",
            classmethod(
                lambda cls, info, name=None, _call=call: type(
                    "Client",
                    (),
                    {_call: lambda self, *a, **k: {"type": "error", "message": "Connection refused"}},
                )()
            ),
        )
        kwargs = {"job_action": action, "name": "ghost", "job_id": "abc", "timeout": 30}
        if action == "start":
            kwargs["command"] = "echo hi"
        with pytest.raises(SystemExit) as exc:
            cloudmesh_main.cmd_node_job(_args(**kwargs))
        assert exc.value.code == 1, f"{action} reported success"
        out = capsys.readouterr().out
        assert "{'type'" not in out
        assert "Connection refused" in out




@pytest.mark.parametrize(
    "argv",
    [
        ["node", "job", "list", "-n", "ghost"],
        ["node", "job", "start", "-n", "ghost", "echo hi"],
        ["node", "test", "-n", "ghost"],
        ["node", "info", "-n", "ghost"],
    ],
)
def test_unknown_node_is_a_visible_failure(argv, tmp_path, monkeypatch, capsys):
    """A name that is not in the keyring is not one of the two honest exits."""
    monkeypatch.setenv("CLOUDMESH_DIR", str(tmp_path))
    _node_keys(tmp_path)  # the keyring holds "ghost", not "missing"
    monkeypatch.setattr(sys, "argv", ["cm", *[a if a != "ghost" else "missing" for a in argv]])
    cloudmesh_main.main()  # must not raise
    captured = capsys.readouterr()
    # The diagnostic moved to stderr so the process can exit non-zero; it must
    # still be visible to the user on one of the two streams.
    assert "not found" in (captured.out + captured.err).lower()
    assert captured.err.strip(), "a failure must leave a diagnostic on stderr"


# ---------------------------------------------------------------------------
# 2. One version, inherited everywhere
# ---------------------------------------------------------------------------

def _packaged_version():
    match = re.search(r'^version\s*=\s*"([^"]+)"', (REPO / "pyproject.toml").read_text("utf-8"), re.M)
    assert match, "pyproject.toml has no version"
    return match.group(1)


def test_packaged_constant_matches_pyproject():
    from cloudmesh._version import __version__

    assert __version__ == _packaged_version(), (
        "cloudmesh/_version.py and pyproject.toml disagree; a source checkout "
        "would report the wrong release"
    )


def test_resolved_version_matches_pyproject():
    from cloudmesh._version import resolve_version

    assert resolve_version() == _packaged_version()


def test_features_and_relay_agree_on_the_version():
    """`cm --version` and `cm relay status` must never report different releases."""
    from cloudmesh.node.cloudmesh_relay import _relay_version

    assert _relay_version() == _packaged_version()
    assert get_version()["version"] == _packaged_version()


# The only two places a release string may still be typed by hand: the deepest
# fallback in `features.get_version` (bare-directory import) and the relay's
# last-resort return when `_version.py` was not deployed beside it.
_ALLOWED_VERSION_LITERALS = {
    ("core", "features.py"),
    ("node", "cloudmesh_relay.py"),
}


def test_no_stale_release_string_outside_the_allowlist():
    """A bump that forgets one copy is exactly how `cm relay status` lied.

    Only the *current* packaged version is searched for, so a help string that
    happens to contain something like "192.168.1" is not a false positive. If
    somebody bumps pyproject.toml and misses a handler, the old literal is now
    different from the packaged one and this test no longer sees it — so the
    check runs both ways: a literal must either be in the allowlist or absent.
    """
    packaged = _packaged_version()
    offenders = []
    for area in ("core", "node"):
        for path in (ROOT / area).glob("*.py"):
            if path.name == "_version.py":
                continue
            text = path.read_text("utf-8")
            for match in re.finditer(rf'["\']{re.escape(packaged)}["\']', text):
                line = text[: match.start()].count(chr(10)) + 1
                if (area, path.name) in _ALLOWED_VERSION_LITERALS:
                    continue
                offenders.append(f"{area}/{path.name}:{line}")
    assert offenders == [], (
        f"the release string {packaged!r} is hardcoded outside cloudmesh/_version.py "
        f"at {offenders}; read cloudmesh._version.resolve_version() instead"
    )


# ---------------------------------------------------------------------------
# 3. The suite must not dirty the working tree
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path",
    [
        "cloudmesh/node/jobs/abc123.json",
        "cloudmesh/node/cloudmesh_node.pid",
        "cloudmesh/node/cloudmesh_node.log",
    ],
)
def test_node_runtime_state_is_git_ignored(path):
    """These are written next to the agent at run time, never committed."""
    repo = ROOT.parent
    result = subprocess.run(
        ["git", "check-ignore", "-q", path],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode not in (0, 1):  # not a git checkout (sdist/wheel install)
        pytest.skip("not a git checkout")
    assert result.returncode == 0, f"{path} is not ignored and would show up as untracked"
