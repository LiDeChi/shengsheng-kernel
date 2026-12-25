import json
import tempfile
import time
import unittest
from pathlib import Path

from shengsheng.desk import Desk
from shengsheng.kernel import BODY, DEFAULT_IDENTITY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all, replay_call


class Writer(EchoModel):
    def complete(self, messages, tools=None):
        result = super().complete(messages, tools)
        self.tools = tools
        if self.calls == 1:
            writes = {
                "index/note": "one",
                "data/on_signal.js": 'return signal.send ? {writes:{"data/emit.txt":read("index/note")}} : {}',
                "data/assemble.js": 'const prior=JSON.parse(view_file(trigger.reasons[0].previous));'
                                    'return [{role:"user",content:prior.output.slice(-12)}]',
            }
            result.update(text="<html>" + "A"*8000 + "tail</html>",
                          tool_calls=[dict(id="a", name=BODY, args=dict(writes=writes, next_timer_s=20))])
        return result


class AbiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = Kernel(tmp.name, Writer(), evolve=True)
        self.kernel.init()
        self.desk = Desk(self.kernel)

    def turn(self, key):
        state = self.desk.state("proj-default")
        return self.desk.turn(dict(mindId=state["mindId"], projectId="proj-default", version=state["version"],
                                   requestId=key, sources={}, user=key))

    def test_history_and_signal(self):
        self.assertLessEqual(len(DEFAULT_IDENTITY), 300)
        first = self.turn("create")
        self.assertEqual(first["toolCalls"], [])
        self.assertEqual(self.kernel.model.tools[-1]["function"]["name"], BODY)
        self.assertIn("self_timer", (self.root/"wake/triggers.json").read_text())
        path = self.kernel.on_signal({"send": True})
        self.assertEqual((self.root/path).read_text(), "one")
        self.assertIsNone(self.kernel.on_signal({"send": False}))
        self.turn("change")
        self.assertEqual(self.kernel.model.last[0]["content"], first["content"][-12:])
        (self.root/"desk/history/000001.json").unlink()
        self.assertEqual(replay_all(self.kernel), dict(calls=2, failed=[], log_chain_ok=True))
        manifest = self.root/"calls/000001.json"
        data = json.loads(manifest.read_text())
        data["tool_calls"].clear()
        manifest.write_text(json.dumps(data))
        self.assertFalse(replay_call(self.kernel, "000001")["derived_ok"])

    def test_wrong_ledger_arity_replays_the_repair(self):
        self.kernel.body.write("data/assemble.js", b"return view_ledger(1);", "mind")
        self.turn("repair")
        self.assertIn("ledger()", self.kernel.model.last[0]["content"])
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_wrong_file_arity_replays_the_repair(self):
        self.kernel.body.write("data/assemble.js", b'return view_file("index/a", 1);', "mind")
        self.turn("repair")
        self.assertIn("file()", self.kernel.model.last[0]["content"])
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_oversized_assembly_is_repairable(self):
        script = b'return [{role:"user",content:"x".repeat(9000)}]'
        self.kernel.body.write("data/assemble.js", script, "mind")
        self.turn("repair")
        self.assertIn("input exceeds token ceiling", self.kernel.model.last[0]["content"])
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_live_deadline_replays_even_when_frozen_reads_are_faster(self):
        read = self.kernel.body.read

        def slow_read(rel, actor, origin=None):
            if rel == "data/input":
                time.sleep(0.08)
            return read(rel, actor, origin)

        self.kernel.body.read = slow_read
        code = 'return [{role:"user",content:view_file("data/input")}]'
        self.kernel.body.write("data/input", b"x" * 9000, "mind")
        self.kernel.body.write("data/assemble.js", code.encode(), "mind")
        call_id = self.turn("repair")["manifest"]["callId"]
        manifest = self.kernel.body.read_json(f"calls/{call_id}.json", "test")
        self.assertTrue(manifest["assembly_timed_out"])
        replay = replay_call(self.kernel, call_id)
        self.assertTrue(replay["derived_ok"])
        self.assertEqual(replay["messages"][0]["content"], f"Repair data/assemble.js: timeout: 50ms\n{code}")
        unverified = replay_call(self.kernel, call_id, receipts={})
        self.assertFalse(unverified["derived_ok"])
        self.assertIn("input exceeds token ceiling", unverified["messages"][0]["content"])

    def test_frozen(self):
        self.kernel.evolve = False
        self.turn("create")
        self.assertIsNone(self.kernel.model.tools)
        self.assertFalse((self.root/"index/note").exists())
