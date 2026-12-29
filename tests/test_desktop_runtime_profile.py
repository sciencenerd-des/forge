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


def test_runtime_profile_treats_blocked_orjson_as_unavailable(monkeypatch):
    def installed(name):
        if name == "forge-pge-desktop-runtime":
            return "0.1.0"
        raise PackageNotFoundError(name)

    monkeypatch.setattr(desktop, "version", installed)
    monkeypatch.setattr(desktop, "build_identity", lambda: {"revision": "a" * 40, "protocol": 1})
    monkeypatch.setitem(desktop.sys.modules, "orjson", None)
    assert desktop.runtime_profile() == {
        "kind": "desktop-only",
        "version": "0.1.0",
        "orjson_available": False,
        "revision": "a" * 40,
        "protocol": 1,
    }


def test_matches_pair_rejects_non_string_revision():
    from forge_pge.control_plane import desktop_contract

    profile = {"kind": "desktop-only", "orjson_available": False, "revision": "a" * 40, "protocol": 1}
    assert desktop_contract.matches_pair(profile, None, 1) is False  # type: ignore[arg-type]
    assert desktop_contract.matches_pair(profile, 123, 1) is False  # type: ignore[arg-type]


def test_desktop_pair_rejects_duplicate_entries_and_extra_keys(tmp_path):
    import importlib.util
    import json
    from pathlib import Path
    from zipfile import ZipFile

    script = Path(__file__).resolve().parents[1] / "scripts" / "desktop_pair.py"
    spec = importlib.util.spec_from_file_location("desktop_pair", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    app = tmp_path / mod.APP
    app.write_bytes(b"zip")
    wheel = tmp_path / "forge_pge_desktop_runtime-0.1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as zf:
        zf.writestr(mod.BUILD_ENTRY, json.dumps({"revision": "a" * 40, "protocol": 1, "extra": True}))
    with pytest.raises(ValueError, match="shape"):
        mod.paired_manifest(tmp_path)

    with ZipFile(wheel, "w") as zf:
        zf.writestr(mod.BUILD_ENTRY, json.dumps({"revision": "a" * 40, "protocol": 1}))
        zf.writestr(mod.BUILD_ENTRY, json.dumps({"revision": "b" * 40, "protocol": 1}))
    with pytest.raises(ValueError, match="exactly one desktop build identity"):
        mod.paired_manifest(tmp_path)

    with ZipFile(wheel, "w") as zf:
        zf.writestr(mod.BUILD_ENTRY, json.dumps({"revision": "a" * 40, "protocol": 1}))
    manifest = mod.paired_manifest(tmp_path)
    assert manifest["protocol"] == 1 and manifest["revision"] == "a" * 40


@pytest.mark.parametrize(
    "raw",
    [
        b'{"revision":"' + b"a" * 40 + b'","revision":"' + b"a" * 40 + b'","protocol":1}',
        b'{"revision":"' + b"a" * 40 + b'","protocol":2,"protocol":1}',
        b'{"revision":"' + b"a" * 40 + b'","protocol":1}' + b" " * 1024,
        b'["revision","protocol"]',
        ('{"revision":"' + "a" * 40 + '","protocol":1}').encode("utf-16"),
    ],
)
def test_runtime_and_packager_reject_same_invalid_identity(tmp_path, monkeypatch, raw):
    import importlib.util
    from pathlib import Path
    from zipfile import ZipFile

    from forge_pge.control_plane import desktop_contract

    build = tmp_path / "_desktop_build.json"
    build.write_bytes(raw)
    monkeypatch.setattr(desktop_contract, "_BUILD", build)
    with pytest.raises(RuntimeError, match="Invalid desktop build identity"):
        desktop_contract.build_identity()

    script = Path(__file__).resolve().parents[1] / "scripts/desktop_pair.py"
    spec = importlib.util.spec_from_file_location("desktop_pair", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / mod.APP).write_bytes(b"zip")
    wheel = tmp_path / "forge_pge_desktop_runtime-0.1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(mod.BUILD_ENTRY, raw)
    with pytest.raises(ValueError):
        mod.paired_manifest(tmp_path)


def test_build_identity_reads_one_extra_byte_and_preserves_missing_source_mode(tmp_path, monkeypatch):
    import json

    from forge_pge.control_plane import desktop_contract

    build = tmp_path / "_desktop_build.json"
    monkeypatch.setattr(desktop_contract, "_BUILD", build)
    assert desktop_contract.build_identity() == {"revision": None, "protocol": 1}
    value = {"revision": "a" * 40, "protocol": 1}
    raw = json.dumps(value).encode().ljust(1024)
    build.write_bytes(raw)
    assert desktop_contract.build_identity() == value
    build.write_bytes(raw + b" ")
    with pytest.raises(RuntimeError, match="Invalid desktop build identity"):
        desktop_contract.build_identity()


def test_build_identity_does_not_read_an_unbounded_file(monkeypatch):
    from io import BytesIO

    from forge_pge.control_plane import desktop_contract

    reads = []

    class TrackedStream(BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    class OversizeIdentity:
        def is_symlink(self):
            return False

        def is_file(self):
            return True

        def open(self, mode):
            assert mode == "rb"
            return TrackedStream(b" " * 4096)

    monkeypatch.setattr(desktop_contract, "_BUILD", OversizeIdentity())
    with pytest.raises(RuntimeError, match="Invalid desktop build identity"):
        desktop_contract.build_identity()
    assert reads == [1025]


def test_build_identity_rejects_symlinks(tmp_path, monkeypatch):
    import json

    from forge_pge.control_plane import desktop_contract

    target = tmp_path / "real.json"
    target.write_text(json.dumps({"revision": "a" * 40, "protocol": 1}), encoding="utf-8")
    link = tmp_path / "_desktop_build.json"
    link.symlink_to(target)
    monkeypatch.setattr(desktop_contract, "_BUILD", link)
    with pytest.raises(RuntimeError, match="Invalid desktop build identity"):
        desktop_contract.build_identity()
    target.unlink()
    with pytest.raises(RuntimeError, match="Invalid desktop build identity"):
        desktop_contract.build_identity()
