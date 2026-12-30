import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bridges.codex import CodexModel, LoginRequired, _result


class CloudSubscriptionTest(unittest.TestCase):
    def test_only_network_settings_and_codex_home_reach_the_cli(self):
        network = dict(HTTPS_PROXY="http://proxy:3128", NO_PROXY="localhost",
                       http_proxy="http://proxy:3128", SSL_CERT_FILE="/host/ca.pem",
                       CODEX_HOME="/home/test/.codex", CODEX_PROXY_CERT="/host/ca.crt")
        hidden = dict(OPENAI_API_KEY="unused", SHENGSHENG_API_KEY="unused", CODEX_API_KEY="unused",
                      SHENGSHENG_BASE_URL="unused", OPENAI_BASE_URL="unused",
                      OPENAI_ORG_ID="unused", CODEX_ACCESS_TOKEN="unused")
        with tempfile.TemporaryDirectory() as cwd, patch.dict(os.environ, {**network, **hidden}, clear=True):
            client = CodexModel()
            self.assertEqual(client._command(cwd, [])[1]["env"], {"CODEX_HOME": network["CODEX_HOME"]})
            os.environ["SHENGSHENG_CODEX_CLOUD"] = "1"
            for names in (None, []):
                cmd, opts, _ = client._command(cwd, names)
                self.assertEqual(opts["env"], network)
            self.assertIn('forced_login_method="chatgpt"', cmd)
            self.assertIn("--no-subagents", cmd)
            self.assertEqual(cmd[cmd.index("--web-search") + 1], "disabled")
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")

    def test_warning_is_not_authentication(self):
        for line in ("Not logged in using ChatGPT", "Logged in using an API key", ""):
            with self.assertRaises(LoginRequired):
                _result(0, "", line, None, None)

    def test_login_or_failed_turn_never_proves_a_reply(self):
        with patch("bridges.codex.subprocess.run") as run:
            run.side_effect = [
                subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT"),
                subprocess.CompletedProcess([], 1, json.dumps({"type": "turn.failed"}), "401"),
            ]
            with self.assertRaises(RuntimeError):
                CodexModel().complete([dict(role="user", content="test")])
            self.assertEqual(run.call_count, 2)
