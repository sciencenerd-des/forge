"""Run the actual macOS application bundles with disposable state and a local fixture."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen

APP_ID = "io.forgepge.desktop"
SMOKE_ID = "io.forgepge.desktop-smoke"
SERVICE = "io.forgepge.desktop.strata"
KEY = "synthetic-native-smoke-key"
MODEL = "fixture-desktop-qwen"
SOURCE = "def remaining(requested, used):\n    return requested\n"


def wait(predicate, description, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.15)
    raise RuntimeError(f"Timed out waiting for {description}")


def config(app_id):
    root = Path.home() / "Library" / "Application Support" / app_id
    assert not root.exists(), f"Native smoke only uses fresh state: {root}"
    root.mkdir(parents=True, mode=0o700)
    target = root / "runtime.json"
    # Intentionally invalid: the disposable WebView must show the recovery
    # checklist and use Start in the same window after the file is repaired.
    target.write_text(json.dumps({"python": "relative-invalid-python"}))
    target.chmod(0o600)
    return root


def launch(bundle):
    plist = bundle / "Contents" / "Info.plist"
    import plistlib
    executable = plistlib.loads(plist.read_bytes())["CFBundleExecutable"]
    return subprocess.Popen([str(bundle / "Contents" / "MacOS" / executable)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def ready(root):
    for item in root.glob("ready-*.json"):
        row = json.loads(item.read_text())
        try:
            with urlopen(f"http://127.0.0.1:{row['port']}/health", timeout=1) as response:
                if response.status == 200:
                    return row
        except OSError:
            continue
    return None


def verify_protected(row):
    try:
        with urlopen(f"http://127.0.0.1:{row['port']}/inbox/sessions", timeout=2):
            raise AssertionError("Desktop runtime allowed unauthenticated access")
    except HTTPError as exc:
        assert exc.code == 401


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def shutdown(app, service=None):
    if app.poll() is None:
        app.terminate()
        try:
            app.wait(8)
        except subprocess.TimeoutExpired:
            app.kill()
            app.wait(5)
    if service:
        wait(lambda: not alive(service["pid"]), "owned Python shutdown", timeout=12)


def rows(root, table):
    db = root / "state" / "control.db"
    if not db.is_file():
        return []
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as con:
        try:
            return con.execute(f"select * from {table}").fetchall()
        except sqlite3.OperationalError:
            return []


def contains(root, table, message):
    return any(message in str(row) for row in rows(root, table))


def verified_usage(root):
    db = root / "state" / "control.db"
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as con:
        receipt, = con.execute("select receipt from inbox_tasks").fetchone()
    parsed = json.loads(receipt)
    assert parsed["review"]["execution"] == "not_run"
    assert parsed["review"]["token_usage"] == {
        "turns": [
            {"prompt_tokens": 256, "completion_tokens": 50, "total_tokens": 306, "total_source": "reported"},
            {"prompt_tokens": 256, "completion_tokens": 50, "total_tokens": 306, "total_source": "derived"},
        ],
        "total_tokens": 612,
    }


def capture(path):
    # Some hosted runners expose a window server without screen-recording permission.
    result = subprocess.run(["/usr/sbin/screencapture", "-x", str(path)], timeout=10, check=False)
    if result.returncode or not path.is_file():
        print("Mac screenshot unavailable on this host; native app assertions still ran.")


@contextlib.contextmanager
def fixture_keychain(directory):
    old = subprocess.check_output(["security", "list-keychains", "-d", "user"], text=True)
    paths = [line.strip().strip('"') for line in old.splitlines() if line.strip()]
    chain = directory / "forge-ci.keychain-db"
    password = "synthetic-keychain-password"
    subprocess.run(["security", "create-keychain", "-p", password, str(chain)], check=True)
    try:
        subprocess.run(["security", "unlock-keychain", "-p", password, str(chain)], check=True)
        subprocess.run(["security", "add-generic-password", "-a", "forge", "-s", SERVICE,
                        "-w", KEY, "-A", str(chain)], check=True)
        subprocess.run(["security", "list-keychains", "-d", "user", "-s", str(chain), *paths], check=True)
        yield
    finally:
        subprocess.run(["security", "list-keychains", "-d", "user", "-s", *paths], check=True)
        subprocess.run(["security", "delete-keychain", str(chain)], check=True)


@contextlib.contextmanager
def local_model():
    seen = {"count": [], "generate": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, value):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def auth(self):
            if self.headers.get("Authorization") == "Bearer " + KEY:
                return True
            self.send(401, {})
            return False

        def do_GET(self):
            assert self.path == "/v1/models"
            if self.auth():
                self.send(200, {"data": [{"id": MODEL, "owned_by": "strata", "created": 42,
                    "status": {"value": "loaded"}, "context_length": 262144,
                    "max_context_length": 262144, "max_model_len": 262144}]})

        def do_POST(self):
            if not self.auth():
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            assert KEY.encode() not in body
            data = json.loads(body)
            assert data["model"] == MODEL and data["strata_mcp"] is False and data["tool_choice"] == "none"
            if self.path == "/tokenize":
                seen["count"].append(data)
                self.send(200, {"count": 256, "tokens": [4] * 256, "max_model_len": 262144})
                return
            assert self.path == "/v1/chat/completions" and data == seen["count"][-1]
            seen["generate"].append(data)
            user = json.loads(data["messages"][-1]["content"])
            if "read_file_result" in user:
                assert user["read_file_result"] == SOURCE
                result = {"name": "edit_file", "arguments": {"path": "accounting.py",
                    "old_string": "return requested", "new_string": "return requested - used"}}
            else:
                result = {"name": "read_file", "arguments": {"path": "accounting.py"}}
            usage = {"prompt_tokens": 256, "completion_tokens": 50}
            if len(seen["generate"]) == 1:
                usage["total_tokens"] = 306
            self.send(200, {"model": MODEL, "choices": [{"finish_reason": "stop",
                "message": {"content": json.dumps(result)}}], "usage": usage})

    with ThreadingHTTPServer(("127.0.0.1", 18991), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield seen
        finally:
            server.shutdown()
            thread.join(3)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("production", type=Path)
    parser.add_argument("smoke", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    assert platform.system() == "Darwin" and platform.machine() == "arm64"
    args.directory.mkdir(exist_ok=True, parents=True)
    checkout = args.directory / "synthetic"
    checkout.mkdir()
    (checkout / "accounting.py").write_text(SOURCE)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "accounting.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "synthetic"], check=True)
    app = launch(args.production)
    try:
        time.sleep(1.5)
        assert app.poll() is None, "The app must open when runtime configuration is missing"
    finally:
        shutdown(app)
    # The missing-config launch created a private data directory and lock.
    root = Path.home() / "Library" / "Application Support" / APP_ID
    assert not (root / "runtime.json").exists() and not list(root.glob("ready-*.json"))
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    (root / "runtime.json").write_text(json.dumps({"python": sys.executable, "projects": []}))
    production = launch(args.production)
    service = None
    try:
        service = wait(lambda: ready(root), "production .app readiness")
        verify_protected(service)
        capture(args.directory / "forge-production.png")
        print("Production .app opened on macOS ARM64 and proved authenticated sidecar readiness.")
    finally:
        shutdown(production, service)

    root = config(SMOKE_ID)
    with fixture_keychain(args.directory), local_model() as model:
        app = launch(args.smoke)
        service = None
        try:
            wait(lambda: (root / "owner.lock").exists(), "native workspace lock")
            # The initial start does not retry automatically. Let the native
            # driver observe the blocked stage; then replace only fixture config.
            time.sleep(2)
            assert not list(root.glob("ready-*.json")), "Invalid config unexpectedly started"
            staged = root / "runtime.repaired"
            staged.write_text(json.dumps({"python": sys.executable,
                "projects": [{"id": "fixture", "name": "Synthetic native checkout", "checkout": str(checkout)}]}))
            staged.chmod(0o600)
            staged.replace(root / "runtime.json")
            service = wait(lambda: ready(root), "native fixture runtime after same-window recovery", timeout=65)
            verify_protected(service)
            wait(lambda: contains(root, "inbox_sessions", "Native smoke confirmed reload after first-run recovery"),
                 "Strata review and rendered receipt after native WebView recovery and reload", timeout=120)
            assert not contains(root, "inbox_sessions", "Native smoke confirmed relaunch"), (
                "Relaunch checkpoint appeared before the original application stopped"
            )
            records = rows(root, "inbox_tasks")
            assert len(records) == 1 and "review_ready" in str(records) and "not_run" in str(records)
            assert KEY not in str(records) and len(model["generate"]) == 2
            verified_usage(root)
            assert (checkout / "accounting.py").read_text() == SOURCE
            capture(args.directory / "forge-native-review.png")
            print("Native WebView recovered from invalid config in the same window, approved a Docker-free Strata goal and rendered the saved review-only patch.")
        finally:
            shutdown(app, service)

        first_pid = service["pid"]
        app = launch(args.smoke)
        service = None
        try:
            service = wait(lambda: ready(root), "owned runtime after app relaunch")
            assert service["pid"] != first_pid, "Relaunch reused the original owned runtime"
            wait(lambda: contains(root, "inbox_sessions", "Native smoke confirmed relaunch"),
                 "saved receipt after native relaunch", timeout=55)
            assert len(rows(root, "inbox_tasks")) == 1, "Relaunch created another review task"
            assert len(model["generate"]) == 2
            verified_usage(root)
            print("Native relaunch rendered the persisted receipt and 612 verified synthetic tokens without repeating inference.")
        finally:
            shutdown(app, service)


if __name__ == "__main__":
    main()
