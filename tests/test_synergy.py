"""Runtime boundaries; the end-to-end run separately requires subscribed live decisions."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import BodyError, canonical
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all
from shengsheng.sandbox import SandboxFault


class Synergy(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.k=Kernel(self.root,None,evolve=True)
        self.k.init()

    def test_existing_desk_keeps_its_own_assembly_and_materials(self):
        from shengsheng.models import EchoModel
        k = Kernel(self.root, EchoModel())
        k.body.write("data/assemble.js", b'return ["identity","trigger"];', "designer")
        k.wake([dict(kind="commission", actor="B", text="choose", materials={"option":"reader-order"})])
        self.assertIn("reader-order", str(k.model.last))
        self.assertFalse(k.body.exists("data/habitat/world.js"))
        resumed = Kernel(self.root, None, evolve=True)
        resumed.observe("feedback", dict(kind="annotation", work_id="film"))
        self.assertEqual(resumed.body.read("data/assemble.js", "desk"), b'return ["identity","trigger"];')
        self.assertFalse(replay_all(resumed)["failed"])

    def test_one_projected_receipt_and_no_phantom_wake(self):
        k=self.k
        k._install("world","file_changed",glob="world/**/*")
        e=k.observe("feedback",dict(kind="annotation",work_id="film",origin="human",action="trim"),"first")
        path=e["data"]["path"]
        self.assertEqual(e["origin"],"env")
        self.assertEqual(k.body.read_json(path,"desk")["origin"],"env")
        self.assertIn(path,k.body.read_json("index/first/world.json","desk")["facts"][-1]["value"])
        self.assertEqual(k.body.archive_count("data/archive/first/facts/film/annotation.jsonl"),1)
        self.assertIsNone(k.tick())
        self.assertFalse(k.body.exists("index/proj-default/world.json"))
        self.assertEqual(replay_all(k),dict(calls=0,failed=[],log_chain_ok=True))
        (self.root/path).write_bytes(b"{}")
        self.assertIn(path,replay_all(k)["failed"])

    def test_no_cross_author_or_channel_write(self):
        for ch,project in (("../data","p"),("search","../other")):
            with self.assertRaises(ValueError):
                self.k.observe(ch,{"kind":"web_page"},project)
        with self.assertRaises(BodyError):
            self.k.commission("search","x",topic="no provider")
        with self.assertRaises(SandboxFault):
            self.k._local("data/habitat/author.js",dict(author_id="../escape",phase="search",inputs={}))
        self.assertFalse((self.root/"world").exists())

    def test_replay_checks_latest_snapshot_and_every_receipt(self):
        path="data/authors/a/env/v0001.json"
        for n in (1,2):
            self.k.artifact("facts",path,canonical(dict(revision=n)),"mind")
        restored={}
        self.assertFalse(replay_all(self.k,restored)["failed"])
        self.assertEqual(restored[path],canonical(dict(revision=2)))
        (self.root/path).unlink()
        self.assertIn(path,replay_all(self.k)["failed"])

    def test_reject_ineligible_cohort_before_model(self):
        prefix="data/authors/subject/"
        for rel,value in (("env/v0002.json",dict(version="v0002")),("research.json",dict(topic="scope")),
                          ("expectations.json",dict(min_sample_size=5,metric="completion_rate"))):
            self.k.body.write_json(prefix+rel,value,"mind")
        e=self.k.observe("feedback",dict(kind="creator_csv",author_id="subject",sample_size=0,
                                          eligible=False,metric="completion_rate",samples=[],min_sample_size=5))
        with self.assertRaises(SandboxFault):
            self.k._local("data/habitat/author.js",dict(author_id="subject",phase="feedback",inputs=dict(feedback=e["data"]["path"])))
        self.assertFalse(self.k.body.glob("calls/*.json"))
        self.assertFalse(self.k.body.exists("sys/pain.jsonl"))

    def test_exclusive_writers_cannot_use_stale_event_tails(self):
        first=Kernel(self.root,None,evolve=True,exclusive=True)
        with first.body.writer:
            file=self.root/"owner.tmp"
            file.touch()
            with self.assertRaises(BlockingIOError):
                Kernel(self.root,None,evolve=True,exclusive=True)
            self.assertTrue(file.exists())
            first.observe("feedback",dict(kind="annotation",work_id="film"))
        other=Kernel(self.root,None,evolve=True,exclusive=True)
        with other.body.writer:
            other.observe("feedback",dict(kind="annotation",work_id="film"))
            self.assertEqual(other.events.seq,first.events.seq+1)
            self.assertTrue(other.events.verify("desk"))

    def test_paired_commission_keeps_full_request_and_no_ui_context(self):
        from shengsheng.models import EchoModel
        k = self.k
        k.model = EchoModel()
        request = [{"kind":"commission", "text":"x"*5000+"tail"}]
        for paired in (False, True):
            k.paired = paired
            call = k.wake(request)
            record = k.body.read_json(f"calls/{call}.json", "test")
            self.assertNotIn("commit", record)
            self.assertNotIn("project", record["trigger"])
            self.assertIsNone(record["tools"])
            self.assertIn("x"*5000+"tail", k.model.last[0]["content"])
        self.assertFalse(replay_all(k)["failed"])

    def test_author_partial_commit_recovers_once(self):
        k = self.k
        queued = "desk/author.json"
        path = "data/authors/a/research.json"
        k.body.write_json(queued, dict(kind="research_planned", author_id="a", source="unit",
                                      writes={path:"{}", "data/authors/a/selection.json":"{}"}), "kernel")
        write = k.body.write
        def interrupt(rel, *args, **kwargs):
            if rel.endswith("selection.json"):
                raise OSError("interrupted")
            return write(rel, *args, **kwargs)
        k.body.write = interrupt
        self.assertRaises(OSError, k._finish_author)
        self.assertTrue(k.body.exists(path))
        self.assertTrue(k.body.exists(queued))
        k = Kernel(self.root, None, evolve=True)
        self.assertFalse(k.body.exists(queued))
        second = "data/authors/a/selection.json"
        self.assertTrue(k.body.exists(second))
        facts = [e["data"]["path"] for e in k.events.read("test") if e["type"] == "facts"]
        self.assertCountEqual(facts, [path, second])
        self.assertEqual([e["type"] for e in k.events.read("test")].count("research_planned"),1)
        self.assertFalse(replay_all(k)["failed"])

    def test_automated_feedback_requires_isolation_and_current_acceptance(self):
        from bridges.studio import _revision, is_isolated
        k = self.k
        anchor = "a"*64
        history = [("v0013", {"data":{}, "hash":anchor})]
        item = dict(kind="annotation", author_id="test", source="freestyle-paper", input_source="playwright",
                    text="unit", target="unit", work_id="test", manifest_sha256="b"*64, env_version="v0013", env_event=anchor)
        path = k.observe("feedback", item)["data"]["path"]
        self.assertRaisesRegex(ValueError, "isolated", _revision, k, "test", path, history)
        k.observe("feedback", dict(kind="studio_isolated", author_id="test"))
        self.assertTrue(is_isolated(k, "test"))
        self.assertFalse(is_isolated(k, "other"))
        self.assertRaisesRegex(ValueError, "accepted work", _revision, k, "test", path, history)
        self.assertRaisesRegex(ValueError, "current", _revision, k, "other", path, history)
        done = ("v0014", {"data":{"decision":{"source":path}}})
        self.assertEqual(_revision(k, "test", path, [*history,done]), done)
        self.assertEqual(k.body.glob("calls/*.json"), [])

    def test_crash_after_expectation_pain_does_not_repeat_it(self):
        k = self.k
        change = dict(kind="expectation_miss", author_id="a", source="first", writes={},
                      decision=dict(source="world/feedback/first.json"))
        k.body.write_json("desk/author.json", change, "kernel")
        def interrupt(*args):
            raise OSError("interrupted")
        k.events.append = interrupt
        self.assertRaises(OSError, k._finish_author)
        self.assertEqual(len(k.body.since("sys/pain.jsonl", 0)[0]), 1)
        k = Kernel(self.root, None, evolve=True)
        self.assertEqual(len(k.body.since("sys/pain.jsonl", 0)[0]), 1)
        self.assertEqual(k.events.read("test")[-1]["type"], "expectation_miss")
        second = dict(change, source="second", decision=dict(source="world/feedback/second.json"))
        k.body.write_json("desk/author.json", second, "kernel")
        k._finish_author()
        self.assertEqual([r["source"] for r in k.body.since("sys/pain.jsonl", 0)[0]],
                         [change["decision"]["source"], second["decision"]["source"]])
