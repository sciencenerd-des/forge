"""Public synthetic corpus controls; reference patches are not model output."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_batch_test_action import request_test
from test_batch_test_action import scripted as scripted
from test_inbox import HEADERS
from test_inbox import setup_inbox as setup_inbox
from test_strata_batch import KEY, MODEL
from test_strata_batch import provider as provider

from evals.desktop_coding_cases import CASES, classify, report_row
from forge_pge.control_plane import api
from forge_pge.control_plane import strata_batch as batch

# Separate positive controls, never included in a model prompt or oracle digest.
FIXES = {
    "integer-money": {
        "money.py": "def total(prices):\n    return sum(prices)\n",
        "display.py": "def render(paise):\n    sign = '-' if paise < 0 else ''\n    return f'{sign}{abs(paise) // 100}.{abs(paise) % 100:02d}'\n",
    },
    "inclusive-window": {
        "bounds.py": "def normalize(a, b):\n    return min(a, b), max(a, b)\n",
        "window.py": "from bounds import normalize\n\ndef select(values, a, b):\n    lo, hi = normalize(a, b)\n    return [v for v in values if lo <= v <= hi]\n",
    },
    "stable-labels": {
        "labels.py": "def normalize(label):\n    return label.strip().casefold()\n",
        "unique.py": "from labels import normalize\n\ndef collect(labels):\n    return list(dict.fromkeys(v for v in map(normalize, labels) if v))\n",
    },
    "pagination": {
        "pages.py": "def count(length, size):\n    if size <= 0:\n        raise ValueError('size')\n    return (length + size - 1) // size\n",
        "slice_page.py": "def page(items, index, size):\n    if index < 0 or size <= 0:\n        raise ValueError('page')\n    return items[index * size:(index + 1) * size]\n",
    },
    "retry-budget": {
        "budget.py": "def allowed(attempts, limit):\n    return attempts < limit\n",
        "delay.py": "def seconds(retry):\n    return 2 ** min(retry - 1, 3)\n",
        "policy.py": "from budget import allowed\nfrom delay import seconds\n\ndef retry_delay(ok, attempts, limit):\n    return seconds(attempts) if not ok and allowed(attempts, limit) else None\n",
    },
    "csv-total": {
        "fields.py": "import csv\nimport io\n\ndef quote(text):\n    buffer = io.StringIO()\n    csv.writer(buffer).writerow([text])\n    return buffer.getvalue().removesuffix('\\r\\n')\n",
        "aggregate.py": "def total(values):\n    return sum(v for v in values if v is not None)\n",
    },
}


def test_corpus_identity_and_bounded_syntax():
    assert len(CASES) == len({c.id for c in CASES}) == len({c.digest for c in CASES}) == 6
    assert set(FIXES) == {c.id for c in CASES}
    for case in CASES:
        assert 1 <= len(case.goal) <= 120 and case.goal.isprintable()
        assert set(FIXES[case.id]) == set(case.files)
        assert 2 <= len(case.files) <= 3
        for path, code in case.files.items():
            assert code != FIXES[case.id][path]
            compile(code, path, "exec")
            compile(FIXES[case.id][path], path, "exec")
        compile(case.contract, "test_contract.py", "exec")
        assert report_row(case, None, inference="not_run")["status"] == "not_run"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_trusted_oracle_sensitivity(case, tmp_path):
    # Only these checked-in pure synthetic fixtures are run locally, never
    # provider output or user projects. Each one-file reversion must fail.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text(case.contract)
    for reverted in ("all", None, *case.files):
        for path, text in case.files.items():
            (tmp_path / path).write_text(text if reverted in ("all", path) else FIXES[case.id][path])
        _check_contract(tmp_path, 0 if reverted is None else 1)


def _check_contract(tmp_path, expected_exit):
    result = subprocess.run([sys.executable, "-I", "-B", "-m", "pytest", "-q",
                             "-c", os.devnull, "-p", "no:cacheprovider", "tests"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=20,
                            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    assert result.returncode == expected_exit, result.stdout + result.stderr


def _receipt(states=("failed", "passed"), comparison="failure_to_pass"):
    return {"status": "blocked" if states[-1] == "no_tests" else states[-1],
            "verification_result": {"applied": False, "comparison": comparison,
            "runs": [{"phase": name, "status": state, "exit_code": {"failed": 1, "passed": 0, "no_tests": 5}[state],
                      "isolation_config_verified": True, "cleanup": "removed", "container_id": char * 64}
                     for name, state, char in zip(("baseline", "candidate"), states, ("a", "b"))]}}


@pytest.mark.parametrize("states,comparison,expected", [
    (("failed", "passed"), "failure_to_pass", "passed"),
    (("failed", "failed"), "both_failed", "failed"),
    (("passed", "failed"), "regression", "failed"),
    (("passed", "passed"), "both_passed", "blocked"),
    (("no_tests",), None, "no_tests"),
    (("failed",), None, "blocked"),
    (("failed", "passed"), "both_failed", "blocked"),
])
def test_report_outcome(states, comparison, expected):
    receipt = _receipt(states, comparison)
    row = report_row(CASES[0], receipt, inference="scripted", elapsed_ms=3)
    assert row["status"] == expected and not row["real_model_acceptance_eligible"]
    assert row["case_sha256"] == CASES[0].digest


@pytest.mark.parametrize("field,value", [("cleanup", "unconfirmed"), ("isolation_config_verified", False),
                                         ("exit_code", 5), ("container_id", "a" * 64)])
def test_unconfirmed_evidence_never_passes(field, value):
    receipt = _receipt()
    receipt["verification_result"]["runs"][1][field] = value
    assert classify(receipt) == "blocked"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
@pytest.mark.parametrize("mode", [
    pytest.param("mock", id="mock_receipt"),
    pytest.param("docker", id="real_docker_corpus", marks=pytest.mark.skipif(
        os.getenv("FORGE_REAL_DOCKER_TESTS") != "1", reason="requires trusted Docker")),
])
def test_corpus_inbox(case, mode, setup_inbox, provider, request):
    if mode == "mock":
        request.getfixturevalue("scripted")
    _, _, repo = setup_inbox
    client = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 4200))
    for path, code in case.files.items():
        (repo / path).write_text(code)
    (repo / "tests").mkdir()
    (repo / "tests/test_contract.py").write_text(case.contract)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "independent public development contract"], cwd=repo, check=True)
    provider["files"] = case.files
    provider["reply"] = {"edits": [{"path": p, "old_string": s, "new_string": FIXES[case.id][p]}
                                  for p, s in case.files.items()]}
    sid = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS,
                       json={"id": sid, "project_id": "fixture", "title": case.goal}).status_code == 201
    route = f"/inbox/sessions/{sid}/tasks"
    before = time.monotonic()
    res = client.post(route, headers=HEADERS, json={"id": str(uuid4()), "action": batch.ACTION,
                      "model": MODEL, "targets": sorted(case.files), "endpoint": provider["url"]})
    assert res.status_code == 201, res.text
    task = res.json()
    endpoint = route + "/" + task["id"]
    body = {"digest": task["digest"]}
    assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    res = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert res.is_success, res.text
    source = res.json()
    assert source["receipt"]["status"] == "review_ready"
    _, _, endpoint, body = request_test((client, repo, route, source), approve=True)
    res = client.post(endpoint + "/run", headers=HEADERS, json=body)
    assert res.is_success, res.text
    receipt = res.json()["receipt"]
    row = report_row(case, receipt, inference="scripted", elapsed_ms=round((time.monotonic() - before) * 1000))
    if mode == "docker":
        print(json.dumps(row, sort_keys=True))
    assert row["status"] == "passed", receipt
    assert len(provider["generations"]) == 1
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""


@pytest.mark.parametrize("case_id,path,implementation", [
    ("integer-money", "display.py", "def render(paise):\n    return f'{paise / 100:.2f}'\n"),
    ("pagination", "pages.py", "import math\ndef count(length, size):\n"
     "    if size <= 0: raise ValueError('size')\n    return math.ceil(length / size)\n"),
    ("csv-total", "fields.py", """def quote(text):
    if any(c in text for c in (',', '"', '\\n')):
        return '"' + text.replace('"', '""') + '"'
    return text
"""),
], ids=["float-money", "float-ceiling", "unquoted-carriage-return"])
def test_oracle_rejects_near_miss(case_id, path, implementation, tmp_path):
    # Reviewed, fixed negative controls. Never execute a live provider response here.
    case = next(c for c in CASES if c.id == case_id)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text(case.contract)
    for filename, text in FIXES[case_id].items():
        (tmp_path / filename).write_text(implementation if filename == path else text)
    _check_contract(tmp_path, 1)


@pytest.mark.parametrize("implementation,expected", [
    ("""import csv
import io

def quote(text):
    buffer = io.StringIO(newline='')
    csv.writer(buffer).writerow([text])
    return buffer.getvalue()
""", 1),
    ("""def quote(text):
    return '"' + text.replace('"', '""') + '"'
""", 0),
], ids=["whole-record-not-field", "always-quote"])
def test_csv_field_composition(implementation, expected, tmp_path):
    # The existing reference fix already covers minimal quoting.
    case = next(c for c in CASES if c.id == "csv-total")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text(case.contract)
    (tmp_path / "aggregate.py").write_text(FIXES[case.id]["aggregate.py"])
    (tmp_path / "fields.py").write_text(implementation)
    _check_contract(tmp_path, expected)


@pytest.mark.parametrize("index,bad_code", [(0, True), (1, False), (0, 1.0), (1, 0.0)])
def test_noninteger_exit_cannot_count_as_a_pass(index, bad_code):
    receipt = _receipt()
    receipt["verification_result"]["runs"][index]["exit_code"] = bad_code
    assert classify(receipt) == "blocked"


def test_no_tests_requires_an_integer_exit():
    receipt = _receipt(("no_tests",), None)
    receipt["verification_result"]["runs"][0]["exit_code"] = 5.0
    assert classify(receipt) == "blocked"


@pytest.mark.parametrize("runs", [None, 42, "oops", {}, [None], [{"status": "passed", "exit_code": []}]])
def test_malformed_runs_are_blocked(runs):
    receipt = _receipt()
    receipt["verification_result"]["runs"] = runs
    assert classify(receipt) == "blocked"


@pytest.mark.parametrize("field,value", [
    ("container_id", int("1" * 64)), ("status", []), ("exit_code", {}),
])
def test_malformed_candidate_evidence_is_blocked(field, value):
    receipt = _receipt()
    receipt["verification_result"]["runs"][1][field] = value
    assert classify(receipt) == "blocked"


@pytest.mark.parametrize("receipt", [[], {"verification_result": ["oops"]}])
def test_malformed_receipt_is_blocked(receipt):
    assert classify(receipt) == "blocked"


def test_no_tests_requires_a_valid_prefix_and_no_application():
    receipt = _receipt(("failed", "no_tests"), None)
    assert classify(receipt) == "no_tests"
    receipt["verification_result"]["applied"] = True
    assert classify(receipt) == "blocked"
    receipt["verification_result"]["applied"] = False
    receipt["verification_result"]["runs"][0]["cleanup"] = "unconfirmed"
    assert classify(receipt) == "blocked"
    assert classify(_receipt(("no_tests", "no_tests"), None)) == "blocked"
