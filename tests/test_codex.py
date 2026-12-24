import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from shengsheng.codex import CodexModel, LoginRequired, parse_turn
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all


def reply(calls):
    text = json.dumps({"text": "已整理", "calls": calls})
    return "\n".join(map(json.dumps, [
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": {"input_tokens": 41, "output_tokens": 9}},
    ]))


class SubscriptionTest(unittest.TestCase):
    @patch("shengsheng.codex.subprocess.run")
    def test_login_required_before_sending_input(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "Logged in using an API key")
        with self.assertRaises(LoginRequired):
            CodexModel().complete([{"role": "user", "content": "private"}])
        self.assertEqual(run.call_count, 1)
        self.assertIsNone(run.call_args.kwargs["input"])

    @patch("shengsheng.codex.subprocess.run")
    @patch.dict("os.environ", {"SHENGSHENG_CODEX_MODEL": ""})
    def test_cli_turn_and_offline_replay(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT"),
            subprocess.CompletedProcess([], 0, reply([]), ""),
        ]
        with tempfile.TemporaryDirectory() as root:
            kernel = Kernel(root, CodexModel())
            kernel.init()
            kernel.say("整理任务")
            call = kernel.tick()
            record = kernel.body.read_json(f"calls/{call}.json", "test")
            self.assertEqual((record["prompt_tokens"], record["completion_tokens"]), (41, 9))
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.3-astra")
            self.assertEqual(record["model"], "gpt-6.3-astra")
            prompt = run.call_args.kwargs["input"]
            self.assertIn("整理任务", prompt)
            self.assertEqual(kernel.body.blob_get(record["driver_input"], "test").decode(), prompt)
            self.assertEqual(replay_all(kernel)["failed"], [])
            self.assertEqual(run.call_count, 2)

    @patch.dict("os.environ", {"SHENGSHENG_CODEX_MODEL": "subscription-model"})
    def test_explicit_experiment_model_takes_precedence(self):
        self.assertEqual(CodexModel().name, "subscription-model")
        self.assertEqual(CodexModel("trial-model").name, "trial-model")

    def test_surface_tools(self):
        output = reply([{"name": "create", "arguments": '{"kind":"checklist"}'}])
        self.assertEqual(parse_turn(output, ["create"])["tool_calls"][0]["args"], {"kind": "checklist"})
        with self.assertRaises(ValueError):
            parse_turn(output, [])
        with self.assertRaises(ValueError):
            parse_turn("", [])
