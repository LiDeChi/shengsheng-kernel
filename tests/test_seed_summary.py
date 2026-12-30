"""The provided plan selects bounded host summaries and scoped inputs."""
import json
from tempfile import TemporaryDirectory
import unittest

from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from shengsheng.sandbox import SandboxFault


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.k = Kernel(self.enterContext(TemporaryDirectory()), EchoModel(), evolve=True)
        self.k.init()

    def test_budget_summary_is_exact_and_pinned(self):
        k = self.k
        k.body.meter("mind", "model", "offline", 0, prompt_tokens=103, completion_tokens=17)
        k.body.meter("sandbox", "read", "data/ordinary", 1111)
        key = k.wake([dict(kind="timer", trigger="test")])
        report = k.body.read_json(f"calls/{key}.json", "kernel")
        messages = k.model.last
        row, = [m["content"] for m in messages if m["content"].startswith("## 资源消耗\n")]
        costs = json.loads(row.split("\n", 1)[1])
        journal = k.body.ledger_rows(upto=report["ledger_seq"])
        self.assertEqual(costs["model"]["tokens"], 120)
        self.assertEqual(costs["read"]["bytes"], sum(r["bytes"] for r in journal if r["op"] == "read"))
        self.assertEqual(sum(t["count"] for t in costs.values()), len(journal))
        k.body.meter("mind", "model", "offline", 0, prompt_tokens=4, completion_tokens=9)
        self.assertFalse(replay_all(k)["failed"])

    def test_destination_check_is_fresh_after_the_model(self):
        k, prefix = self.k, "data/authors/sample/"
        k.body.write_json(prefix+"env/v0001.json", dict(version="v0001", author_id="sample", rules={}), "kernel")
        query = dict(phase="produce", author_id="sample", inputs=dict(head="v0001", anchor="a", env_event="a"))
        program = "data/habitat/author.js"
        self.assertIn("prompt", k._local(program, query))
        k.body.write_json(prefix+"specs/v0001.json", [{"title":"concurrent"}], "kernel")
        with self.assertRaisesRegex(SandboxFault, "missing environment event"):
            k._local(program, dict(query, answer=dict(works=[{}])))
        self.assertEqual(k.body.read_json(prefix+"specs/v0001.json","kernel"), [{"title":"concurrent"}])
