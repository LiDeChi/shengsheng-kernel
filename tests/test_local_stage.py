"""Desk protocol regressions for local stage readers, collection and control."""
import tempfile
import unittest

from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel, OUTBOX, TRIGGERS
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

ITEM = dict(object_id="a", kind="item", visits=1, dwellMs=22, triggers=1, lastAction="click")
WINDOW = dict(id="first", name="component", kind="stage", type="summary", time=.25, at=100,
              taps=1, hits=0, seeks=0, total=0, lit=0, hash="v1-abcd1234", objects=[ITEM])


class LocalStageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.k = Kernel(tmp.name, EchoModel(), evolve=True)
        self.k.init()
        self.d = Desk(self.k)
        self.ids = dict(mindId=self.d.mind_id, projectId="test", version=1)

    def test_local_signal_capture_and_retry(self):
        self.k._evolve(dict(writes={"data/on_signal.js":"return {wake:!!signal.stage}"}))
        for item in [dict(ITEM,name="private"),dict(ITEM,lastAction="notes"),dict(ITEM,memory="private")]:
            with self.assertRaises(DeskError):
                self.d.signal(dict(self.ids, stage=dict(WINDOW, objects=[item])))
        for invalid in [dict(WINDOW, objects=[ITEM,ITEM]),dict(WINDOW,taps=0,objects=[])]:
            with self.assertRaises(DeskError):
                self.d.signal(dict(self.ids,stage=invalid))
        with self.assertRaises(DeskError):
            self.d.signal(dict(self.ids, component=[]))
        for _ in range(2):
            self.d.signal(dict(self.ids, stage=WINDOW))
        state = self.d.state("test")
        self.assertFalse(state["share"] or state["lastShared"])
        for path in ("wake/signals.jsonl","log/events.jsonl"):
            self.assertNotIn(b"object_id",self.k.body.read(path,"test"))
        self.assertEqual(state["mindStatus"]["stage"], dict(id="first",at=100))
        self.assertIsNone(self.d.state("other")["mindStatus"]["stage"])
        self.assertTrue(self.k.tick())
        self.assertEqual(len(self.k.body.read_json("calls/000001.json","test")["trigger"]["reasons"]), 1)
        self.assertIsNone(self.k.tick())
        self.d.control(dict(self.ids, action="capture", channel="component", value="off"))
        self.assertFalse(self.d.state("test")["mindStatus"]["stageSignals"])
        with self.assertRaises(DeskError):
            self.d.signal(dict(self.ids,version=2,stage=dict(WINDOW,at=101)))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_receipt_expires_and_stage_cannot_be_replayed_as_chat(self):
        self.k.body.clock = lambda: 5
        self.d.signal(dict(self.ids, stage=WINDOW))
        self.assertTrue(self.d.state("test")["mindStatus"]["stage"])
        self.k.body.clock = lambda: 125
        self.assertIsNone(self.d.state("test")["mindStatus"]["stage"])
        with self.assertRaises(DeskError):
            self.d.turn(dict(self.ids, requestId="duplicate", sources={"component":[WINDOW]}, user="hello"))
        self.assertFalse(self.k.body.exists("desk/current.json"))

    def test_failed_gate_not_acknowledged(self):
        self.k._evolve({"writes":{"data/on_signal.js":"throw Error('unavailable')"}})
        with self.assertRaises(DeskError) as error:
            self.d.signal(dict(self.ids,stage=WINDOW))
        self.assertEqual(error.exception.status,503)
        self.assertIsNone(self.d.state("test")["mindStatus"]["stage"])
        self.k._evolve({"writes":{"data/on_signal.js":"return {wake:true}"}})
        self.d.signal(dict(self.ids,stage=WINDOW))
        self.assertTrue(self.k.tick())

    def test_failed_shared_gate_cannot_look_like_silence(self):
        ids = dict(self.ids, projectId="proj-default")
        self.d.control(dict(ids, action="share", value="on"))
        readings = [dict(softwareId="notes", revision=1, metrics={"checked":1})]
        self.k._evolve({"writes":{"data/on_signal.js":"throw Error('unavailable')"}})
        with self.assertRaises(DeskError) as error:
            self.d.signal(dict(ids, component=readings))
        self.assertEqual(error.exception.status, 503)
        self.assertFalse(self.d.state("proj-default")["lastShared"])
        self.k._evolve({"writes":{"data/on_signal.js":"return {wake:false}"}})
        self.d.signal(dict(ids, component=readings))
        self.assertEqual(self.d.state("proj-default")["lastShared"], readings)
        self.assertEqual(sum(e["type"] == "desk_signal" for e in self.k.events.read("test")), 1)

    def test_same_id_different_works_and_restart(self):
        record = dict(type="document",appearance="printed",spec_path="data/catalog",
                      source_work="first",history_pointer="data/story#L2-L2")
        self.k.body.write_json("data/stages/test/first.json",{"a":record},"mind")
        self.k.body.write("data/catalog",b"paper","mind")
        self.k.body.write("data/story",b"earlier\nnow","mind")
        obj = dict(stageId="first", object_id="a", kind="item", name="ticket",spec_path="data/forged")
        for stage in ("first","second"):
            self.d.favorite(dict(self.ids,object=dict(obj,stageId=stage),enabled=True))
        self.assertFalse(self.d.state("other")["favorites"])
        desk = Desk(Kernel(self.k.body.root,EchoModel(),evolve=True))
        saved = {x["stageId"]:x for x in desk.state("test")["favorites"]}
        self.assertEqual(len(saved),2)
        self.assertTrue(saved["first"]["linked"])
        self.assertEqual(saved["first"]["spec_path"],"data/catalog")
        self.assertNotIn("spec_path",saved["second"])
        self.assertFalse(saved["second"]["linked"])
        desk.favorite(dict(self.ids,object=obj,enabled=False))
        self.assertEqual(desk.state("test")["favorites"],[saved["second"]])
        self.assertFalse(replay_all(desk.kernel)["failed"])

    def test_stop_is_scoped_and_preserves_cursor(self):
        self.k._evolve(dict(writes={"data/on_signal.js":"return {wake:true}"}))
        rows = [dict(project=p, callId=str(i), actions=[dict(name="draw")])
                for i,p in enumerate(("test","other","test"))]
        self.k.body.write_json(OUTBOX,rows,"desk")
        for op in [dict(action="veto",targetId="0"),dict(action="stop",targetId="1")]:
            with self.assertRaises(DeskError):
                self.d.control(self.ids | op)
        self.d.control(dict(self.ids,action="stop",targetId="0"))
        state = self.d.state("test",0)
        self.assertEqual(state["cursor"],2)
        self.assertEqual(state["outbox"][0]["actions"],[])
        self.assertEqual(self.d.state("test",1)["outbox"],[rows[2]])
        self.assertEqual(self.d.state("other",0)["outbox"],[rows[1]])
        self.assertFalse(state["paused"])
        self.d.control(dict(self.ids,action="pause"))
        self.assertTrue(self.d.state("test")["paused"])
        self.d.control(dict(self.ids,action="resume"))
        self.assertTrue(self.k.body.read_json(TRIGGERS,"test")[-1]["enabled"])
        self.d.control(dict(self.ids,action="veto",targetId="global"))
        self.assertTrue(self.d.state("test")["paused"])
        self.assertFalse(self.k.body.read_json(TRIGGERS,"test")[-1]["enabled"])
