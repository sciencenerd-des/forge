"""Write or verify the app ZIP + exact desktop wheel artifact manifest."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from zipfile import ZipFile

APP = "Forge-macOS-ARM64.app.zip"
MANIFEST = "Forge-desktop-pair.json"


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def paired_manifest(directory: Path) -> dict:
    wheels = sorted(directory.glob("forge_pge_desktop_runtime-*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one desktop runtime wheel.")
    wheel = wheels[0]
    with ZipFile(wheel) as archive:
        with archive.open("forge_pge/_desktop_build.json") as stream:
            identity = json.load(stream)
    revision, protocol = identity["revision"], identity["protocol"]
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Invalid wheel build revision.")
    if type(protocol) is not int or protocol != 1:
        raise ValueError("Unsupported desktop protocol.")
    return {
        "schema": 1, "revision": revision, "protocol": protocol, "profile": "desktop-only",
        "app": {"filename": APP, "sha256": sha(directory / APP)},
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
        if json.loads(target.read_text(encoding="utf-8")) != manifest:
            raise SystemExit("Desktop pair checksum or build identity mismatch.")
    else:
        target.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("Verified desktop pair:", manifest["revision"])


if __name__ == "__main__":
    main()
