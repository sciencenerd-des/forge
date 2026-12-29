"""Compatibility contract shared by the private wheel and desktop host."""
from __future__ import annotations

import json
import re
from pathlib import Path

PROTOCOL = 1
_BUILD = Path(__file__).resolve().parents[1] / "_desktop_build.json"


def build_identity() -> dict:
    if not _BUILD.is_file():
        return {"revision": None, "protocol": PROTOCOL}
    try:
        raw = json.loads(_BUILD.read_text(encoding="utf-8"))
        if (
            set(raw) != {"revision", "protocol"}
            or type(raw["protocol"]) is not int
            or raw["protocol"] != PROTOCOL
            or not isinstance(raw["revision"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", raw["revision"])
        ):
            raise ValueError("Invalid desktop build identity.")
        return raw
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
