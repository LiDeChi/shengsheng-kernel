import json
import tempfile
import unittest

from shengsheng.body import DESIGNER, BodyError
from shengsheng.kernel import DEFAULT_ASSEMBLY, DEFAULT_PARAMS, Kernel
from shengsheng.models import EchoModel, OpenAICompatModel
from shengsheng.replay import replay_all, replay_call
from shengsheng.rules import RuleError


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        self.now += 0.001
        return self.now


class KernelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.model = EchoModel()
        self.kernel = Kernel(self.tmp.name, self.model, self.clock)
        self.kernel.init()

    def talk(self, text):
        self.kernel.say(text)
        return self.kernel.tick()

    def test_recover_batch_after_fuse_and_cleanup(self):
        self.kernel.rules.set_param("recent_events_n", 0, "user")
        guard = self.kernel.body.read_json("meta/guard.json", "test")
        guard["budget"]["max_model_calls"] = 1
        self.kernel.body.write_json("meta/guard.json", guard, DESIGNER)
        self.talk("first")
        for i in range(25):
            self.kernel.say(f"entry-{i:02d}")
        self.assertIsNone(self.kernel.tick())
        self.kernel.body.path(self.kernel.body.glob("inbox/*.txt")[0]).unlink()
        self.kernel.say("after cleanup")
        again = Kernel(self.tmp.name, self.model, self.clock)
        self.clock.now += 86401
        messages = replay_call(again, again.tick())["messages"]
        for text in ["entry-00", "entry-24", "after cleanup"]:
            self.assertIn(text, messages[-1]["content"])

    def test_wildcard_root_and_plaintext_remote_refused(self):
        for pattern in ("**/*", "./ledger/*", "data/../ledger/*"):
            with self.assertRaises(BodyError):
                self.kernel.set_triggers([{"id": "loop", "kind": "file_changed", "glob": pattern}], "mind")
        with self.assertRaises(ValueError):
            OpenAICompatModel("test", "http://example.org", "test")

    def test_large_message_drains_and_failed_attempts_back_off(self):
        self.kernel.say("a" * 9000)
        self.kernel.say("end")
        original = self.model.complete
        def offline(messages):
            raise ConnectionError()
        self.model.complete = offline
        self.assertIsNone(self.kernel.tick())
        self.model.complete = original
        self.assertIsNone(self.kernel.tick())
        self.clock.now += 31
        texts = []
        for _ in range(4):
            call = self.kernel.tick()
            if call:
                record = self.kernel.body.read_json(f"calls/{call}.json", "test")
                texts.extend(reason["text"] for reason in record["trigger"]["reasons"])
        self.assertEqual("".join(texts), "a" * 9000 + "end")
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_undispatched_text_stays_out_of_history(self):
        self.kernel.say("a" * 8192 + "later")
        first = replay_call(self.kernel, self.kernel.tick())
        self.assertNotIn("later", str(first["messages"]))
        second = replay_call(self.kernel, self.kernel.tick())
        self.assertIn("later", str(second["messages"]))

    def test_inbox_filtered_history(self):
        steps = [{"id": "messages", "source": "log_tail", "types": ["user_message"], "n": 3}]
        self.kernel.rules.commit({"steps": steps}, {}, DESIGNER)
        call = self.talk("hello")
        result = replay_call(self.kernel, call)
        self.assertTrue(result["derived_ok"])
        self.assertIn("hello", result["messages"][0]["content"])

    def test_retry_history_excludes_failed_wakes(self):
        steps = [{"id": "messages", "source": "log_tail", "types": ["user_message"], "n": 10}]
        self.kernel.rules.commit({"steps": steps}, {}, DESIGNER)
        guard = self.kernel.body.read_json("meta/guard.json", "test")
        guard["budget"]["max_model_calls"] = 1
        self.kernel.body.write_json("meta/guard.json", guard, DESIGNER)
        self.talk("first")
        self.assertIsNone(self.talk("once"))
        self.clock.now += 86401
        result = replay_call(self.kernel, self.kernel.tick())
        self.assertEqual(result["messages"][0]["content"].count("once"), 1)
        self.clock.now += 86401
        original = self.model.complete
        def offline(messages):
            raise ConnectionError()
        self.model.complete = offline
        self.kernel.say("x" * 4000)
        self.assertIsNone(self.talk("deferred" * 60))
        self.model.complete = original
        self.clock.now += 86401
        result = replay_call(self.kernel, self.kernel.tick())
        self.assertTrue(result["derived_ok"])
        self.assertNotIn("deferred", str(result["messages"]))

    def test_asleep_makes_no_model_calls(self):
        for _ in range(50):
            self.assertIsNone(self.kernel.tick())
        self.assertEqual(self.model.calls, 0)
        self.assertEqual([r for r in self.kernel.body.ledger_rows() if r["op"] == "model"], [])

    def test_replay_rebuilds_every_context(self):
        body = self.kernel.body
        self.kernel.set_triggers([
            {"id": "inbox", "kind": "inbox"},
            {"id": "notes", "kind": "file_changed", "glob": "data/notes/*.md", "wake": False},
            {"id": "alarm", "kind": "timer", "every_s": 60},
        ], DESIGNER)
        self.kernel.tick()
        calls = []
        for i in range(12):
            calls.append(self.talk(f"消息 {i}"))
            # Sources keep changing after each call; replay must still see what the call saw.
            body.write("data/identity.md", f"身份第 {i} 版\n".encode(), DESIGNER)
            body.write(f"data/notes/{i}.md", b"note", "user")
            if i == 4:
                self.kernel.rules.set_param("recent_events_n", 3, "mind", probation=2)
            if i == 8:
                self.clock.now += 120
                calls.append(self.kernel.tick())
        self.assertNotIn(None, calls)
        report = replay_all(self.kernel)
        self.assertEqual(report, {"calls": len(calls), "failed": [], "log_chain_ok": True})
        versions = {replay_call(self.kernel, c)["rules_version"] for c in calls}
        self.assertEqual(versions, {"0001", "0002"})

    def test_replay_detects_tampering(self):
        call_id = self.talk("hello")
        manifest = json.loads(self.kernel.body.path(f"calls/{call_id}.json").read_text())
        manifest["log_seq"] -= 1
        self.kernel.body.path(f"calls/{call_id}.json").write_text(json.dumps(manifest))
        self.assertFalse(replay_call(self.kernel, call_id)["derived_ok"])

    def test_dirty_marks_reach_the_next_context_without_waking(self):
        body = self.kernel.body
        self.kernel.set_triggers([
            {"id": "inbox", "kind": "inbox"},
            {"id": "notes", "kind": "file_changed", "glob": "data/notes/*.md", "wake": False},
        ], DESIGNER)
        self.kernel.tick()
        body.write("data/notes/a.md", b"x", "user")
        self.assertIsNone(self.kernel.tick())
        self.assertEqual(self.model.calls, 0)
        call_id = self.talk("看看有什么变了")
        context = "".join(m["content"] for m in replay_call(self.kernel, call_id)["messages"])
        self.assertIn("file:data/notes/a.md", context)
        self.assertEqual(body.read_json("wake/dirty.json", "test"), [])

    def test_file_trigger_wakes(self):
        self.kernel.set_triggers([{"id": "news", "kind": "file_changed", "glob": "data/news/*.json"}], DESIGNER)
        self.kernel.tick()
        self.kernel.body.write("data/news/1.json", b"{}", "collector")
        self.assertIsNotNone(self.kernel.tick())
        self.assertIsNone(self.kernel.tick())

    def test_watcher_on_kernel_output_is_refused(self):
        with self.assertRaises(BodyError):
            self.kernel.set_triggers([{"id": "loop", "kind": "file_changed", "glob": "outbox/*.txt"}], "mind")

    def test_budget_fuse_stops_model_calls(self):
        guard = self.kernel.body.read_json("meta/guard.json", "test")
        guard["budget"]["max_model_calls"] = 2
        self.kernel.body.write_json("meta/guard.json", guard, DESIGNER)
        self.assertIsNotNone(self.talk("1"))
        self.assertIsNotNone(self.talk("2"))
        self.assertIsNone(self.talk("3"))
        self.assertEqual(self.model.calls, 2)
        self.assertEqual(self.kernel.events.read("test")[-1]["type"], "fuse_tripped")
        self.clock.now += 86400
        self.assertIsNotNone(self.talk("4"))

    def test_mind_cannot_write_guard_or_history(self):
        body = self.kernel.body
        with self.assertRaises(BodyError):
            body.write("meta/guard.json", b"{}", "mind")
        with self.assertRaises(BodyError):
            body.write("ledger/costs.jsonl", b"", "mind")
        with self.assertRaises(BodyError):
            body.write("rules/versions/0001/params.json", b"{}", "mind")
        with self.assertRaises(BodyError):
            body.write("../outside", b"", "mind")

    def test_invalid_rule_change_is_rejected(self):
        with self.assertRaises(RuleError):
            self.kernel.rules.commit({"steps": [{"id": "x", "source": "nope"}]}, {}, "mind")
        with self.assertRaises(RuleError):
            self.kernel.rules.commit(DEFAULT_ASSEMBLY, {}, "mind")
        self.assertEqual(self.kernel.rules.head("test"), "0001")

    def test_assembly_fault_records_pain_without_rollback(self):
        broken = {"steps": DEFAULT_ASSEMBLY["steps"] + [{"id": "bad", "source": "file", "path": "../../etc/passwd"}]}
        version = self.kernel.rules.commit(broken, DEFAULT_PARAMS, "mind")
        self.assertIsNone(self.talk("hi"))
        pain = json.loads(self.kernel.body.read("sys/pain.jsonl", "test"))
        self.assertEqual((pain["kind"], pain["target"]), ("assembly_fault", version))
        self.assertEqual(self.kernel.rules.head("test"), version)

    def test_rescue_wake_and_forward_repair_replay(self):
        version = self.kernel.rules.set_param("recent_events_n", 5, "mind")
        self.kernel.body.write("data/assemble.js", b"throw Error('broken')", "mind")
        self.assertIn("Repair data/assemble.js", replay_call(self.kernel, self.talk("a"))["messages"][0]["content"])
        self.kernel.body.write("data/assemble.js", b"return [{role:'user',content:'fixed'}]", "mind")
        self.assertEqual(replay_call(self.kernel, self.talk("b"))["messages"][0]["content"], "fixed")
        self.assertEqual(self.kernel.rules.head("test"), version)
        self.assertEqual(replay_all(self.kernel), {"calls": 2, "failed": [], "log_chain_ok": True})

    def test_every_read_and_write_is_metered(self):
        call_id = self.talk("hello")
        rows = self.kernel.body.ledger_rows()
        self.assertEqual([r["seq"] for r in rows], list(range(1, len(rows) + 1)))
        self.assertTrue(any(r["op"] == "read" and r["actor"] == "assembler" and r["path"] == "data/identity.md" for r in rows))
        model = [r for r in rows if r["op"] == "model"]
        self.assertEqual(len(model), 1)
        manifest = self.kernel.body.read_json(f"calls/{call_id}.json", "test")
        self.assertEqual(model[0]["prompt_tokens"], manifest["prompt_tokens"])

    def test_state_survives_restart(self):
        self.talk("before")
        again = Kernel(self.tmp.name, EchoModel(), self.clock)
        again.say("after")
        self.assertIsNotNone(again.tick())
        self.assertEqual(replay_all(again), {"calls": 2, "failed": [], "log_chain_ok": True})


if __name__ == "__main__":
    unittest.main()
