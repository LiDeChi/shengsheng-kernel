"""Only a verified subscription may handle an isolated, tool-free voice request."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from shengsheng.paper_voice import (PI_AUTH, PI_LIST, PiLoginRequired, PiVoice, paper_provider, pi_answer)
from shengsheng.paper import valid_route

SOL = "gpt-6.2-sol"
AUTH = dict(provider="openai-codex", authType="oauth", status="ready")
LIST = "openai-codex gpt-6.2-sol\nother gpt-6-luna\nopenai-codex gpt-reserve"


def reply(**overrides):
    content = [dict(type="thinking", thinking="not public"),
               dict(type="text", text=json.dumps(dict(text="12", consult=False)))]
    message = dict(role="assistant", provider="openai-codex", model=SOL, stopReason="stop",
                   usage=dict(input=12, cacheRead=3, output=5), content=content)
    return json.dumps(dict(type="message_end", message=dict(message, **overrides)))


class VoiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, HOME=tmp.name, CODEX_HOME=tmp.name, OPENAI_API_KEY="never-forward")
        env.start()
        self.addCleanup(env.stop)

    def test_exact_subscription_combinations(self):
        route = dict(agent="auto", runner="pi", model="gpt-6-luna")
        self.assertTrue(valid_route(route))
        self.assertTrue(valid_route(dict(route, agent="consult", runner="codex")))
        for change in (dict(agent="pi"), dict(runner="other"), dict(model="gpt-6"), dict(model="openai-codex/gpt-6-luna"),
                       dict(model=[]), dict(model="gpt-reserve"), dict(model="--help"), dict(command="tool")):
            self.assertFalse(valid_route(dict(route, **change)))

    @patch("subprocess.run")
    def test_codex_visibility_and_login(self, run):
        row = dict(slug=SOL, visibility="list", supported_reasoning_levels=[dict(effort="low")])
        rows = [row, dict(row, visibility="hide", slug="gpt-6-luna"), dict(row, slug="other"),
                dict(row, slug="gpt-6-astra", supported_reasoning_levels=[])]
        (Path.home()/"models_cache.json").write_text(json.dumps(dict(models=rows)))
        run.return_value = subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT")
        self.assertEqual(paper_provider("codex")["models"], [dict(id=SOL, name="GPT-6.2 Sol")])
        run.return_value = subprocess.CompletedProcess([], 0, "", "Logged in using an API key")
        self.assertEqual(paper_provider("codex")["error"], "CODEX_LOGIN_REQUIRED")

    @patch("subprocess.run")
    def test_pi_list_without_oauth_is_not_authorization(self, run):
        def catalog(**changes):
            run.side_effect = [subprocess.CompletedProcess([], 0, json.dumps(dict(AUTH, **changes)), ""),
                               subprocess.CompletedProcess([], 0, LIST, "")]
            return paper_provider("pi")
        self.assertEqual(catalog()["models"], [dict(id=SOL, name="GPT-6.2 Sol")])
        for changes in (dict(authType="api_key"), dict(provider="other"), dict(status="expired")):
            item = catalog(**changes)
            self.assertFalse(item["available"])
            self.assertEqual(item["error"], "PI_LOGIN_REQUIRED")
            self.assertTrue(item["reason"] and item["connect"])
            self.assertEqual(item["models"], [])
        self.assertEqual(run.call_count, 5)

    @patch("shengsheng.paper_voice.run_cli")
    def test_pi_process_has_no_tools_repository_or_session(self, run):
        run.side_effect = [(0, json.dumps(AUTH), ""), (0, LIST, ""), (0, reply(), "")]
        model = PiVoice(SOL, voice="auto")
        result = asyncio.run(model.run([dict(role="user", content="7+5")]))
        auth, catalog, command = [c.args for c in run.call_args_list]
        self.assertEqual((auth[0], catalog[0]), (PI_AUTH, PI_LIST))
        args, options, _, stdin = command
        self.assertNotIn("7+5", str(args))
        self.assertIn("7+5", stdin)
        self.assertNotIn("OPENAI_API_KEY", options["env"])
        self.assertFalse(Path(options["cwd"]).exists())
        for flag in ("--no-tools", "--no-session", "--no-extensions", "--no-mcp", "--no-skills",
                     "--no-context-files", "--no-approve", "--offline"):
            self.assertIn(flag, args)
        self.assertEqual((result["text"], result["prompt_tokens"], result["completion_tokens"]), ("12", 15, 5))
        self.assertNotIn("not public", str(result))
        with self.assertRaises(ValueError): asyncio.run(model.run([], [dict(name="x")]))
        run.side_effect = [(0, json.dumps(dict(AUTH, authType="api_key")), "")]
        with self.assertRaises(PiLoginRequired): asyncio.run(model.run([]))
        run.side_effect = [(0, json.dumps(AUTH), ""), (0, "openai-codex gpt-6-luna", "")]
        with self.assertRaises(ValueError): asyncio.run(model.run([]))

    @patch("shengsheng.paper_voice._rejected_login", None)
    @patch("subprocess.run")
    def test_server_login_error_supersedes_a_stale_local_ready_until_login_changes(self, run):
        error = reply(stopReason="error", errorMessage="Your authentication token has expired.")
        with self.assertRaises(PiLoginRequired): pi_answer(error, SOL, "auto")
        self.assertFalse(paper_provider("pi")["available"])
        run.assert_not_called()
        path = Path.home()/".pi/agent/auth.json"
        path.parent.mkdir(parents=True)
        path.touch()
        with self.assertRaises(PiLoginRequired): pi_answer(error, SOL, "auto", login=0)
        run.side_effect = [subprocess.CompletedProcess([], 0, json.dumps(AUTH), ""),
                           subprocess.CompletedProcess([], 0, LIST, "")]
        self.assertTrue(paper_provider("pi")["available"])

    def test_mismatches_and_tools_never_become_text(self):
        for output in (reply(model="other"), reply(provider="other"), reply(stopReason="aborted"),
                       reply(content=[dict(type="toolCall", name="read")]), reply()+"\n"+reply(),
                       reply()+"\n"+json.dumps(dict(type="tool_execution_start")),
                       reply(content=[dict(type="text", text='{"text":"12","consult":false,"calls":[]}')])):
            with self.assertRaises(ValueError): pi_answer(output, SOL, "auto")
