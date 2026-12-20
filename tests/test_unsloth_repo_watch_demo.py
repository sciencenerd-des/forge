import copy
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from scripts import unsloth_repo_watch_demo as demo

RECEIPT = {"id": "fixture", "status": "failed", "commit": "not sent", "reason": "not sent",
           "checks": [{"name": "Resolve HEAD commit", "exit_code": 0},
                      {"name": "Read pinned root tree", "exit_code": 1}]}


def reply(data, **kwargs):
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data), **kwargs}}]}


class DemoTests(unittest.TestCase):
    def test_success_sends_only_allowlisted_facts(self):
        target = copy.deepcopy(RECEIPT)
        target["checks"].append({"name": "private text", "exit_code": 42})
        original = copy.deepcopy(target)

        def transport(base, expected, suffix, key, body):
            self.assertEqual((base, expected, suffix), ("local", "/v1", "/chat/completions"))
            self.assertEqual(key, "key")
            self.assertNotIn("tools", body)
            self.assertNotIn("key", json.dumps(body))
            self.assertIs(body["stream"], False)
            self.assertEqual(json.loads(body["messages"][1]["content"]),
                             {"status": "failed", "checks": {"head": 0, "tree": 1}})
            return reply({"focus": "tree"})

        self.assertEqual(demo.summarize(target, "local", "model", "key", transport),
                         "Unsloth demo: Read pinned root tree exited 1.")
        self.assertEqual(target, original)

    def test_down_and_untrusted_outputs_do_not_promote_verdict(self):
        def down(*_args):
            raise ConnectionRefusedError
        outputs = [None, reply({"focus": "not-run"}), reply({"focus": "tree", "passed": True}),
                   reply({"focus": "head"}, tool_calls=[{"name": "ignored"}])]
        with self.subTest("model down"):
            self.assertEqual(demo.summarize(RECEIPT, "local", "model", "key", down), demo.UNAVAILABLE)
        for output in outputs:
            with self.subTest(output=output):
                self.assertEqual(demo.summarize(RECEIPT, "local", "model", "key",
                                               lambda *_: output), demo.UNAVAILABLE)
        self.assertEqual(RECEIPT["status"], "failed")

    def test_remote_urls_rejected_before_opening_connection(self):
        for url in ("http://localhost:8888/v1", "https://127.0.0.1/v1",
                    "http://example.invalid/v1", "http://127.0.0.1:8888/v1?x=1"):
            with self.subTest(url=url), patch.object(demo.http.client, "HTTPConnection") as open_http:
                with self.assertRaises(ValueError):
                    demo.request_json(url, "/v1", "/chat/completions", "key")
                open_http.assert_not_called()

    def test_redirect_or_oversized_response_rejected_without_retry(self):
        for status, raw in ((302, b"{}"), (200, b"x" * 9)):
            with self.subTest(status=status), patch.object(demo.http.client, "HTTPConnection") as conn:
                res = MagicMock(status=status)
                res.getheader.return_value = "identity"
                res.read.return_value = raw
                conn.return_value.getresponse.return_value.__enter__.return_value = res
                with self.assertRaises(ValueError):
                    demo.request_json("http://127.0.0.1:8888/v1", "/v1",
                                      "/chat/completions", "key", limit=8)
                conn.assert_called_once_with("127.0.0.1", 8888, timeout=8)
                conn.return_value.close.assert_called_once()

    def test_cli_displays_receipt_before_model_blocked(self):
        with (patch.object(demo, "request_json", return_value=[RECEIPT]),
              patch.object(demo, "summarize", return_value=demo.UNAVAILABLE),
              patch.dict(demo.os.environ, {"FORGE_CONTROL_TOKEN": "fake-forge",
                                           "FORGE_UNSLOTH_API_KEY": "fake-unsloth"}),
              patch("sys.stdout", new_callable=io.StringIO) as out):
            self.assertEqual(demo.main(["--model", "advertised-id"]), 3)
            self.assertIn("Forge receipt: failed (authoritative)\n" + demo.UNAVAILABLE,
                          out.getvalue())
