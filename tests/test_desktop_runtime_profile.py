"""The optional desktop-only runtime cannot silently share the full engine."""
from importlib.metadata import PackageNotFoundError

import pytest

from forge_pge.control_plane import desktop


@pytest.mark.parametrize(("packages", "available", "expected"), [
    ({"forge-pge-desktop-runtime": "0.1.0"}, False, "desktop-only"),
    ({"forge-pge": "0.1.0"}, True, "full-or-source"),
    ({}, False, "full-or-source"),
    ({"forge-pge-desktop-runtime": "0.1.0"}, True, None),
    ({"forge-pge-desktop-runtime": "0.1.0", "forge-pge": "0.1.0"}, False, None),
])
def test_runtime_profile_rejects_mixed_lean_environment(monkeypatch, packages, available, expected):
    def installed(name):
        if name not in packages:
            raise PackageNotFoundError(name)
        return packages[name]

    monkeypatch.setattr(desktop, "version", installed)
    monkeypatch.delitem(desktop.sys.modules, "orjson", raising=False)
    monkeypatch.setattr(desktop.importlib.util, "find_spec", lambda name: object() if available else None)
    if expected is None:
        with pytest.raises(RuntimeError, match="clean environment"):
            desktop.runtime_profile()
    else:
        assert desktop.runtime_profile() == {
            "kind": expected,
            "version": packages.get("forge-pge-desktop-runtime") or packages.get("forge-pge"),
            "orjson_available": available,
        }


def test_runtime_profile_treats_blocked_orjson_as_unavailable(monkeypatch):
    def installed(name):
        if name == "forge-pge-desktop-runtime":
            return "0.1.0"
        raise PackageNotFoundError(name)

    monkeypatch.setattr(desktop, "version", installed)
    monkeypatch.setitem(desktop.sys.modules, "orjson", None)
    assert desktop.runtime_profile() == {
        "kind": "desktop-only",
        "version": "0.1.0",
        "orjson_available": False,
    }
