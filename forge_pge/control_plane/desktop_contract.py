"""Compatibility contract shared by the private wheel and desktop host."""
from __future__ import annotations

import json
import re
from pathlib import Path

PROTOCOL = 1
MAX_IDENTITY_BYTES = 1024
_BUILD = Path(__file__).resolve().parents[1] / "_desktop_build.json"


def _reject_dupes(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate desktop identity key.")
        result[key] = value
    return result


def parse_build_identity(data: bytes) -> dict:
    """One bounded, UTF-8 identity decoder for the runtime and packager."""
    if len(data) > MAX_IDENTITY_BYTES:
        raise ValueError("Desktop build identity exceeds size limit.")
    raw = json.loads(data.decode("utf-8"), object_pairs_hook=_reject_dupes)
    if not isinstance(raw, dict) or set(raw) != {"revision", "protocol"}:
        raise ValueError("Invalid desktop build identity shape.")
    if (
        type(raw["protocol"]) is not int
        or raw["protocol"] != PROTOCOL
        or not isinstance(raw["revision"], str)
        or not re.fullmatch(r"[0-9a-f]{40}", raw["revision"])
    ):
        raise ValueError("Invalid desktop build identity.")
    return raw


def build_identity() -> dict:
    if _BUILD.is_symlink():
        raise RuntimeError("Invalid desktop build identity.")
    if not _BUILD.is_file():
        return {"revision": None, "protocol": PROTOCOL}
    try:
        with _BUILD.open("rb") as fh:
            data = fh.read(MAX_IDENTITY_BYTES + 1)
        return parse_build_identity(data)
    except (ValueError, OSError, TypeError) as exc:
        raise RuntimeError("Invalid desktop build identity.") from exc


def matches_pair(profile: dict, revision: str, protocol: int) -> bool:
    return (
        isinstance(revision, str)
        and bool(re.fullmatch(r"[0-9a-f]{40}", revision))
        and type(protocol) is int
        and profile.get("kind") == "desktop-only"
        and profile.get("orjson_available") is False
        and profile.get("revision") == revision
        and type(profile.get("protocol")) is int
        and profile.get("protocol") == protocol
    )
