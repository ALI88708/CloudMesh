"""The packaged version, readable without importing the rest of CloudMesh.

`cloudmesh.node.cloudmesh_relay` ships next to the agent and must stay importable
with nothing but the standard library, so it cannot import `core.features` to ask
what version it is. Keeping the fallback here gives the controller, the agent and
the relay one value to read instead of three literals that drift apart on release.

`pyproject.toml` remains the single source of truth; this constant is what a
source checkout (no installed distribution) falls back to, and
`test_release_metadata.py` pins the two together.
"""

from __future__ import annotations

__version__ = "5.2.0"


def resolve_version():
    """Return the installed distribution's version, else the packaged fallback."""
    try:
        from importlib.metadata import PackageNotFoundError, version as _pkg_version

        try:
            return _pkg_version("cloudmesh")
        except PackageNotFoundError:
            return __version__
        except Exception:
            return __version__
    except Exception:  # pragma: no cover - importlib.metadata is always present
        return __version__
