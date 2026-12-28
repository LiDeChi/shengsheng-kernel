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
