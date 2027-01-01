"""Public development corpus. No model calls, executable imports, or answer patches."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Case:
    id: str
    goal: str
    files: dict[str, str]
    contract: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


IMPORT_ROOT = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"


CASES = (
    Case("integer-money", "Use integer paise throughout; preserve negative adjustments and format exactly two decimal places.",
         {"money.py": "def total(prices):\n    return sum(prices) / 100\n",
          "display.py": "def render(paise):\n    return str(paise)\n"},
         IMPORT_ROOT + """from money import total
from display import render

def test_amounts():
    assert total([101, -1, 200]) == 300
    assert type(total([])) is int

def test_render():
    assert render(101) == '1.01'
    assert render(-5) == '-0.05'
    assert render(0) == '0.00'
    assert render(9007199254740993) == '90071992547409.93'
    assert render(-100000000000000001) == '-1000000000000000.01'

def test_pipeline():
    assert render(total([199, 1])) == '2.00'
"""),
    Case("inclusive-window", "Return all integer observations within inclusive bounds, and normalize reversed bounds.",
         {"bounds.py": "def normalize(a, b):\n    return a, b\n",
          "window.py": "from bounds import normalize\n\ndef select(values, a, b):\n    lo, hi = normalize(a, b)\n    return [v for v in values if lo < v < hi]\n"},
         IMPORT_ROOT + """from bounds import normalize
from window import select

def test_bounds():
    assert normalize(4, -2) == (-2, 4)
    assert normalize(0, 0) == (0, 0)

def test_select():
    assert select([0, 2, 1, 2, 3], 1, 2) == [2, 1, 2]
    assert select([1, 2, 3], 3, 1) == [1, 2, 3]
    assert select([4, 4, 0], 4, 4) == [4, 4]
"""),
    Case("stable-labels", "Normalize labels by stripping whitespace and casefolding; return first-seen unique nonempty normalized labels.",
         {"labels.py": "def normalize(label):\n    return label.lower()\n",
          "unique.py": "from labels import normalize\n\ndef collect(labels):\n    return sorted(set(map(normalize, labels)))\n"},
         IMPORT_ROOT + """from labels import normalize
from unique import collect

def test_normalize():
    assert normalize('  Straße ') == 'strasse'
    assert normalize('  ') == ''

def test_order():
    assert collect(['Z', 'b', ' z ', ' ', 'B', 'a']) == ['z', 'b', 'a']
    assert collect(['Straße', 'STRASSE', '']) == ['strasse']
    assert collect([]) == []
"""),
    Case("pagination", "Use zero-based pages, include partial pages, reject negative index or nonpositive page size.",
         {"pages.py": "def count(length, size):\n    return length // size\n",
          "slice_page.py": "def page(items, index, size):\n    return items[(index - 1) * size:index * size]\n"},
         IMPORT_ROOT + """from pages import count
from slice_page import page
import pytest

def test_count():
    assert count(5, 2) == 3
    assert count(0, 2) == 0
    assert count(6, 2) == 3
    assert count(2**53 + 1, 2) == 2**52 + 1
    with pytest.raises(ValueError):
        count(1, 0)

def test_page():
    assert page([1, 2, 3], 0, 2) == [1, 2]
    assert page([1, 2, 3], 1, 2) == [3]
    assert page([1], 9, 1) == []
    with pytest.raises(ValueError):
        page([1], -1, 1)
    with pytest.raises(ValueError):
        page([1], 0, 0)
"""),
    Case("retry-budget", "Count initial attempt; cap exponential delays at 8 seconds starting at 1 second; never retry success.",
         {"budget.py": "def allowed(attempts, limit):\n    return attempts <= limit\n",
          "delay.py": "def seconds(retry):\n    return retry * 2\n",
          "policy.py": "from budget import allowed\nfrom delay import seconds\n\ndef retry_delay(ok, attempts, limit):\n    return seconds(attempts) if allowed(attempts, limit) else None\n"},
         IMPORT_ROOT + """from budget import allowed
from delay import seconds
from policy import retry_delay

def test_budget():
    assert allowed(1, 2)
    assert not allowed(2, 2)
    assert not allowed(1, 0)

def test_seconds():
    assert [seconds(n) for n in (1, 2, 3, 4, 5, 100)] == [1, 2, 4, 8, 8, 8]

def test_policy():
    assert retry_delay(True, 1, 3) is None
    assert retry_delay(False, 1, 3) == 1
    assert retry_delay(False, 3, 3) is None
"""),
    Case("csv-total", "CSV-quote nonempty text fields with commas, quotes or line breaks; sum only nonmissing integers.",
         {"fields.py": "def quote(text):\n    return text\n",
          "aggregate.py": "def total(values):\n    return sum(values)\n"},
         IMPORT_ROOT + """import csv
import io
from fields import quote
from aggregate import total

def test_text():
    for value in ['blue,red', 'say "yes"', 'a\\nb', 'a\\rb', 'a\\r\\nb', 'plain']:
        field = quote(value)
        assert next(csv.reader([field])) == [value]
        # A whole writerow result also parses alone but splits a larger row.
        record = io.StringIO('left,' + field + ',right\\r\\n', newline='')
        assert list(csv.reader(record, strict=True)) == [['left', value, 'right']]

def test_total():
    assert total([None, 0, -2, 7, None]) == 5
    assert total([None]) == 0
    assert total([]) == 0
"""),
)


def classify(receipt: dict | None) -> str:
    """A verification observation, not a model score or proof of semantic safety."""
    if receipt is None:
        return "not_run"
    if not isinstance(receipt, dict):
        return "blocked"
    result = receipt.get("verification_result")
    if not isinstance(result, dict) or result.get("applied") is not False:
        return "blocked"
    runs = result.get("runs")
    if not isinstance(runs, list) or len(runs) not in (1, 2):
        return "blocked"
    for phase, run in zip(("baseline", "candidate"), runs):
        if (not isinstance(run, dict) or run.get("phase") != phase
                or type(run.get("exit_code")) is not int
                or not isinstance(run.get("status"), str)
                or not isinstance(run.get("container_id"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", run["container_id"])
                or run.get("isolation_config_verified") is not True or run.get("cleanup") != "removed"):
            return "blocked"
        if (run["status"], run["exit_code"]) not in {("failed", 1), ("passed", 0), ("no_tests", 5)}:
            return "blocked"
    # The verifier stops at the first no-tests phase.
    if len(runs) == 2 and (runs[0]["status"] == "no_tests"
                           or runs[0]["container_id"] == runs[1]["container_id"]):
        return "blocked"
    if runs[-1]["status"] == "no_tests":
        if receipt.get("status") == "blocked" and result.get("comparison") is None:
            return "no_tests"
        return "blocked"
    if len(runs) != 2:
        return "blocked"
    states = tuple(r["status"] for r in runs)
    expected = {("failed", "passed"): "failure_to_pass", ("passed", "passed"): "both_passed",
                ("failed", "failed"): "both_failed", ("passed", "failed"): "regression"}
    if result.get("comparison") != expected[states]:
        return "blocked"
    if states == ("failed", "passed") and receipt.get("status") == "passed":
        return "passed"
    if states[-1] == "failed" and receipt.get("status") == "failed":
        return "failed"
    return "blocked"  # passing baseline does not discriminate a repair


def report_row(case: Case, receipt: dict | None, *, inference: str, elapsed_ms: int | None = None) -> dict:
    if inference not in {"not_run", "scripted", "local_model"}:
        raise ValueError("Unknown inference provenance")
    if elapsed_ms is not None and (type(elapsed_ms) is not int or elapsed_ms < 0):
        raise ValueError("Invalid elapsed time")
    if inference == "not_run" and (receipt is not None or elapsed_ms is not None):
        raise ValueError("Unexecuted case cannot include execution evidence")
    return {"schema_version": 1, "case_id": case.id, "case_sha256": case.digest,
            "corpus": "public_development", "inference": inference, "status": classify(receipt),
            "elapsed_ms": elapsed_ms,
            "receipt_sha256": (hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                               if receipt is not None else None),
            "real_model_acceptance_eligible": False}
