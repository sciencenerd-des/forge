"""Write or verify the app ZIP + exact desktop wheel artifact manifest."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
from pathlib import Path
from zipfile import ZipFile

APP = "Forge-macOS-ARM64.app.zip"
MANIFEST = "Forge-desktop-pair.json"
BUILD_ENTRY = "forge_pge/_desktop_build.json"
MAX_IDENTITY_BYTES = 1024


def _protocol() -> int:
    contract = Path(__file__).resolve().parents[1] / "forge_pge" / "control_plane" / "desktop_contract.py"
    spec = importlib.util.spec_from_file_location("_desktop_contract", contract)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load desktop_contract.py.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    protocol = module.PROTOCOL
    if type(protocol) is not int:
        raise RuntimeError("Invalid desktop protocol constant.")
    return protocol


def _regular_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular file for {label}.")
    return path


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def paired_manifest(directory: Path) -> dict:
    wheels = sorted(directory.glob("forge_pge_desktop_runtime-*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one desktop runtime wheel.")
    wheel = _regular_file(wheels[0], "desktop runtime wheel")
    app = _regular_file(directory / APP, "desktop app archive")
    expected_protocol = _protocol()
    with ZipFile(wheel) as archive:
        entries = [info for info in archive.infolist() if info.filename == BUILD_ENTRY]
        if len(entries) != 1:
            raise ValueError("Expected exactly one desktop build identity entry in wheel.")
        if entries[0].file_size > MAX_IDENTITY_BYTES:
            raise ValueError("Desktop build identity exceeds size limit.")
        with archive.open(entries[0]) as stream:
            raw = stream.read(MAX_IDENTITY_BYTES + 1)
        if len(raw) > MAX_IDENTITY_BYTES:
            raise ValueError("Desktop build identity exceeds size limit.")
        identity = json.loads(raw)
    if not isinstance(identity, dict) or set(identity) != {"revision", "protocol"}:
        raise ValueError("Invalid wheel build identity shape.")
    revision, protocol = identity["revision"], identity["protocol"]
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Invalid wheel build revision.")
    if type(protocol) is not int or protocol != expected_protocol:
        raise ValueError("Unsupported desktop protocol.")
    return {
        "schema": 1, "revision": revision, "protocol": protocol, "profile": "desktop-only",
        "app": {"filename": APP, "sha256": sha(app)},
        "wheel": {"filename": wheel.name, "sha256": sha(wheel)},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    manifest = paired_manifest(args.directory)
    if manifest["revision"] != args.revision:
        raise SystemExit("The desktop wheel is not from the expected build revision.")
    target = args.directory / MANIFEST
    if args.verify:
        _regular_file(target, "desktop pair manifest")
        if json.loads(target.read_text(encoding="utf-8")) != manifest:
            raise SystemExit("Desktop pair checksum or build identity mismatch.")
    else:
        target.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("Verified desktop pair:", manifest["revision"])


if __name__ == "__main__":
    main()
