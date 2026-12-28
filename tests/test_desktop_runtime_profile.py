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
    monkeypatch.setattr(desktop, "build_identity", lambda: {"revision": "a" * 40, "protocol": 1})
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
            "revision": "a" * 40,
            "protocol": 1,
        }


@pytest.mark.parametrize(("change", "accepted"), [
    ({}, True),
    ({"revision": "b" * 40}, False),
    ({"protocol": 2}, False),
    ({"protocol": True}, False),
    ({"kind": "full-or-source"}, False),
    ({"orjson_available": True}, False),
    ({"revision": None}, False),
])
def test_exact_app_runtime_pair(monkeypatch, change, accepted):
    monkeypatch.setattr(desktop, "runtime_profile", lambda: {
        "kind": "desktop-only", "orjson_available": False,
        "revision": "a" * 40, "protocol": 1, **change,
    })
    if accepted:
        desktop.require_pair("a" * 40, 1)
    else:
        with pytest.raises(RuntimeError, match="matching desktop-only"):
            desktop.require_pair("a" * 40, 1)
