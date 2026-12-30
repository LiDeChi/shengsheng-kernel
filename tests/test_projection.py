import json
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import sha256
from shengsheng.kernel import Kernel
from shengsheng.sandbox import SandboxFault, run_signal_script


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        self.k = Kernel(self.enterContext(TemporaryDirectory()), None, evolve=True)
        self.k.init()

    def test_versions_repeated_fields_and_raw_receipt(self):
        for value in ("one", "two"):
            rows = [dict(entity="note", attribute="title", value=v) for v in (value, value + "!")]
            event = self.k.observe("feedback", dict(kind="edit", author_id="test", facts=rows), "desk")
            path = event["data"]["path"]
            raw = self.k.body.read(path, "kernel")
            self.assertEqual(path, "world/feedback/" + sha256(raw) + ".json")
            self.assertEqual(json.loads(raw)["facts"], rows)
        file = "index/desk/facts/note/title.json"
        latest = self.k.body.read_json(file, "kernel")
        self.assertEqual((latest["version"], latest["value"], latest["superseded"]["value"]), (4, "two!", "two"))
        self.assertEqual(self.k.body.archive_count("data/archive/desk/facts/note/title.jsonl"), 4)
        reads = [r["path"] for r in self.k.body.ledger_rows() if r["actor"] == "sandbox" and r["op"] == "read"]
        self.assertEqual(reads.count(file), 1)
        self.assertEqual(reads.count("index/desk/world.json"), 1)
        self.assertFalse(any(p.startswith("world/") for p in reads))

    def test_private_second_key_is_refused_and_legacy_single_key_still_works(self):
        k = self.k
        script = "data/habitat/world.js"
        k.body.write("index/desk/a", b"input", "kernel")
        mark = dict(address="file:world/feedback/x", last_seq=10, signal=dict(project="desk"))
        for other in ("index/desk/../other/a", "index/other/a", "calls/request"):
            code = f'return {{state:read("index/desk/a", "{other}")}}'
            k.body.write(script, code.encode(), "designer")
            with self.subTest(other=other), self.assertRaises(SandboxFault):
                k._local(script, mark)
        k.body.write(script, b'return {state:read("index/desk/a")}', "designer")
        self.assertEqual(k._local(script, mark)["state"], "input")

    def test_batched_read_does_not_keep_the_exclusive_writer_alive(self):
        def publish(value):
            owner = Kernel(self.k.body.root, None, evolve=True, exclusive=True)
            return owner.observe("feedback", dict(kind="edit", value=value))

        first = publish("one")
        second = publish("two")
        self.assertGreater(second["seq"], first["seq"])

    def test_warm_worker_never_carries_globals_or_callbacks(self):
        first = 'globalThis.previous = 1; return {state:read("x")}'
        self.assertEqual(run_signal_script(first, {}, None, lambda _: "ok")["state"], "ok")
        second = 'return {state:[typeof previous, typeof Date, typeof Math.random, read("x")]}'
        self.assertEqual(run_signal_script(second, {}, None, lambda _: "new")["state"],
                         ["undefined", "undefined", "undefined", "new"])
