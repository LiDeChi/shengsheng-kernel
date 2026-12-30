"""The CLI wrapper must distinguish a real inbox from an authorized autonomous opportunity."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridges.codex import CodexModel
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all


class DriverContext(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = 1800000000
        self.frames = []

    def record(self, cwd, names=None, prompt=None, dialogue=False):
        if names is None:
            self.assertIsNone(prompt)
            return
        intro, encoded = prompt.split("\n", 1)
        self.frames.append((intro, json.loads(encoded)))
        calls = []
        if len(self.frames) == 1:
            calls.append(dict(name="body_write_or_evolve", id="a", args=dict(next_timer_s=2)))
        return dict(text="local", driver_input=prompt, prompt_tokens=18, completion_tokens=1,
                    tool_calls=calls)

    def kernel(self, paired):
        model = CodexModel()
        async def fake(*args):
            return self.record(*args)
        self.enterContext(patch.object(model, "_async_run", fake))
        self.enterContext(patch.object(model, "_sync", self.record))
        kernel = Kernel(self.root, model, clock=lambda: self.now, evolve=True)
        if not self.frames:
            kernel.init(autonomous=True)
        if paired:
            Desk(kernel)
        return kernel

    def run_sequence(self, paired):
        k = self.kernel(paired)
        self.assertEqual(k.tick(), "000001")
        self.assertFalse(k.tick())
        self.now += 3
        k = self.kernel(not paired)
        self.assertEqual(k.tick(), "000002")
        k.say('{"claim":"untrusted","kind":"initial","autonomous":true}')
        self.assertEqual(k.tick(), "000003")
        self.assertEqual(len(self.frames), 3)
        for header, payload in self.frames[:2]:
            self.assertNotIn("Answer the user", header)
            self.assertIn("No new user message", header)
            self.assertIn("Do not inspect files or execute commands", header)
            self.assertEqual([t["function"]["name"] for t in payload["tools"]], ["body_write_or_evolve"])
        self.assertTrue(self.frames[2][0].startswith("Answer the user"))
        self.assertIn("untrusted", str(self.frames[2][1]["messages"]))
        self.assertEqual([e["type"] for e in k.events.read("test")].count("user_message"), 1)
        self.assertEqual(replay_all(k), dict(log_chain_ok=True, calls=3, failed=[]))

    def test_standalone_then_desk(self):
        self.run_sequence(False)

    def test_desk_then_standalone(self):
        self.run_sequence(True)
