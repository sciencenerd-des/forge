"""Exercise Forge's real pipeline hardening without a model, database, or Docker.

Run from a source checkout: python examples/verification_demo.py
Only the fixed commands below execute, inside an automatically removed temp folder.
This demonstrates one verification primitive, not an autonomous coding run.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "engine")]

from forge_runtime.verification_demo import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
