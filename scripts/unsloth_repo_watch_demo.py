"""Optional Forge Repo Watch receipt smoke with a loopback Unsloth server."""
import argparse
import getpass
import http.client
import json
import os
import sys
from urllib.parse import urlsplit

CHECKS = {"Resolve HEAD commit": "head", "Read pinned root tree": "tree"}
STATUSES = ("passed", "failed", "blocked")
UNAVAILABLE = "Unsloth demo: blocked (local summary unavailable); receipt unchanged."


def request_json(base, expected_path, suffix, token, body=None, limit=16384):
    url = urlsplit(base)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
            or url.username is not None or url.password is not None
            or url.query or url.fragment or url.path.rstrip("/") != expected_path):
        raise ValueError("Expected the local HTTP service URL on a literal loopback address")
    # Direct connection: no proxy environment, redirects, or vendor fallback.
    connection = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=8)
    try:
        connection.request(
            "GET" if body is None else "POST", expected_path + suffix,
            body=None if body is None else json.dumps(body),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                     "Accept": "application/json", "Accept-Encoding": "identity"},
        )
        with connection.getresponse() as response:
            if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
                raise ValueError("Local API did not return an uncompressed success response")
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Local API response too large")
        return json.loads(raw)
    finally:
        connection.close()


def receipt_facts(receipt):
    status = receipt["status"]
    if status not in STATUSES:
        raise ValueError("Unrecognized receipt status")
    checks = {}
    for row in receipt["checks"]:
        if row.get("name") in CHECKS:
            code = row.get("exit_code")
            if type(code) is not int or not -255 <= code <= 255:
                raise ValueError("Invalid receipt exit code")
            checks[CHECKS[row["name"]]] = code
    return {"status": status, "checks": checks}


def summarize(receipt, base, model, token, transport=request_json):
    facts = receipt_facts(receipt)
    try:
        answer = transport(base, "/v1", "/chat/completions", token, {
            "model": model, "stream": False, "temperature": 0, "max_tokens": 128,
            "messages": [
                {"role": "system", "content": (
                    'Choose an observed check to highlight: reply only {"focus":"head"} '
                    'or {"focus":"tree"}. If checks is empty, reply {"focus":"status"}. '
                    "Do not assess, change or embellish the receipt."
                )},
                {"role": "user", "content": json.dumps(facts)},
            ],
        })
        choice = answer["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") != "stop" or message.get("tool_calls"):
            raise ValueError("Unexpected model response")
        data = json.loads(message["content"])
        if not isinstance(data, dict) or data.keys() != {"focus"}:
            raise ValueError("Unexpected model output")
        focus = data["focus"]
        if focus in facts["checks"]:
            label = next(name for name, alias in CHECKS.items() if alias == focus)
            return "Unsloth demo: " + label + " exited " + str(facts["checks"][focus]) + "."
        if focus == "status" and not facts["checks"]:
            return "Unsloth demo: no check completed."
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return UNAVAILABLE


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forge-url", default="http://127.0.0.1:8787")
    parser.add_argument("--unsloth-url", default="http://127.0.0.1:8888/v1")
    parser.add_argument("--model", required=True, help="Model ID advertised by local Unsloth Studio")
    parser.add_argument("--receipt-id", help="Saved receipt ID; defaults to newest receipt")
    args = parser.parse_args(argv)
    try:
        forge_key = os.environ.get("FORGE_CONTROL_TOKEN") or getpass.getpass("Forge control token: ")
        receipts = request_json(args.forge_url, "", "/repo-watch/receipts", forge_key, limit=262144)
        receipt = next(r for r in receipts if not args.receipt_id or r["id"] == args.receipt_id)
        facts = receipt_facts(receipt)
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, StopIteration, EOFError):
        print("No valid saved Forge receipt could be read.", file=sys.stderr)
        return 2
    print("Forge receipt: " + facts["status"] + " (authoritative)", flush=True)
    try:
        token = os.environ.get("FORGE_UNSLOTH_API_KEY") or getpass.getpass("Unsloth inference API key: ")
    except (EOFError, KeyboardInterrupt):
        print(UNAVAILABLE)
        return 3
    if not token:
        print(UNAVAILABLE)
        return 3
    result = summarize(receipt, args.unsloth_url, args.model, token)
    print(result)
    return 3 if result == UNAVAILABLE else 0


if __name__ == "__main__":
    raise SystemExit(main())
