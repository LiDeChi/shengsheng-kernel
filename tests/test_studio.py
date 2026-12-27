"""Cross-boundary checks for the host-only production channel and mutable souls."""
import json
import tempfile
import unittest

from shengsheng.body import sha256
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel, OUTBOX, COMMIT
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class StudioTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = root.name
        self.kernel = Kernel(self.root, EchoModel(), evolve=True)
        self.kernel.init()
        self.desk = Desk(self.kernel)
        self.ids = dict(projectId="garden", version=1, mindId=self.desk.mind_id)
        self.obj = dict(object_id="fox", name="小狐", appearance="纸狐", kind="character")
        self.ref = dict(self.ids, object_id="fox", stageId="first")

    def order(self, key="first", name="stage_work", **extra):
        args = dict(title="森林", intent="跳舞", objects=[self.obj], **extra)
        if name == "stage_work":
            args["stageId"] = key
        self.assertTrue(self.kernel.publish("garden", key, [dict(name=name, args=args, status="done")]))
        return self.desk.jobs("garden")[-1]["args"]["ticketId"]

    def book(self):
        return self.desk.state("garden", cursor=0)

    def send(self, key, **values):
        r = dict(source="paper",kind=key,target_id="fox",ts=2100,
                 payload=dict(stageId="first",instanceId="first",**values))
        self.desk.signal(dict(self.ids,reading=r))

    def package(self, ticket, phase):
        html = "<main>" + ticket + phase + "</main>"
        return dict(self.ids, ticketId=ticket, phase=phase, html=html, artifact_sha256=sha256(html.encode()))

    def complete(self, ticket):
        for phase in ("draft", "complete"):
            self.desk.seal(self.package(ticket,phase))

    def test_ordering_dedupe_and_offline_bytes(self):
        ticket = self.order()
        self.assertFalse(self.desk.jobs("other"))
        draft, final = [self.package(ticket,k) for k in ("draft","complete")]
        for bad in [final,dict(draft,artifact_sha256="wrong"),dict(draft,projectId="other"),dict(draft,version=0)]:
            self.assertRaises(DeskError,self.desk.seal,bad)
        self.desk.seal(draft)
        self.send("param_change",paramKey="tempo",prevValue=7,nextValue=8)
        self.send("object_move",prevX=5,prevY=6,x=7,y=8)
        self.desk.seal(final)
        self.desk.seal(final)
        self.assertFalse(self.desk.jobs("garden"))
        rows = [r["actions"][0]["args"] for r in self.book()["outbox"]]
        self.assertEqual([(r["phase"],r["revision"]) for r in rows],[("outline",1),("draft",2),("complete",3)])
        self.assertEqual(rows[-1]["state"]["objects"]["fox"]["tempo"],8)
        self.assertEqual(rows[-1]["state"]["objects"]["fox"]["x"],7)
        artifacts = {}
        self.assertFalse(replay_all(Kernel(self.root,EchoModel()),artifacts)["failed"])
        self.assertEqual(set(artifacts.values()),{draft["html"].encode(),final["html"].encode()})
        self.kernel.body.path("blobs/"+final["artifact_sha256"]).write_bytes(b"altered")
        self.assertTrue(replay_all(self.kernel)["failed"])

    def test_wal_recovers_interrupted_seal_once(self):
        ticket = self.order()
        prev = self.kernel.body.write_json
        def interrupt(rel,*args,**kwargs):
            if rel==OUTBOX: raise OSError("interrupted")
            return prev(rel,*args,**kwargs)
        self.kernel.body.write_json = interrupt
        draft = self.package(ticket,"draft")
        self.assertRaises(OSError,self.desk.seal,draft)
        self.assertTrue(self.kernel.body.exists(COMMIT))
        self.kernel = Kernel(self.root,EchoModel(),evolve=True)
        self.desk = Desk(self.kernel)
        self.desk.seal(draft)
        self.assertFalse(self.kernel.body.exists(COMMIT))
        self.assertEqual(len(self.book()["outbox"]),2)
        self.assertEqual(sum(e["type"]=="studio_seal" for e in self.kernel.events.read("test")),1)
        self.assertFalse(replay_all(self.kernel)["failed"])

    def test_stop_fences_late_seals(self):
        ticket = self.order()
        self.desk.control(dict(self.ids,action="stop",targetId=ticket))
        self.assertFalse(self.desk.jobs("garden"))
        self.assertRaises(DeskError,self.desk.seal,self.package(ticket,"draft"))
        self.assertEqual(self.book()["outbox"][-1]["actions"][0]["name"],"stop")

    def test_independent_locks_upgrade_and_revival(self):
        self.complete(self.order())
        self.desk.control(dict(self.ref,action="pin"))
        self.assertFalse(self.book()["favorites"])
        resident, = self.book()["mindStatus"]["residents"]
        for n in range(7):
            self.send("param_change",paramKey="tempo",prevValue=n,nextValue=n+1)
        self.send("object_move",prevX=1,prevY=2,x=5,y=6)
        trail = self.kernel.body.read_json("data/habitat/focus.json","test")["actionTrail"]
        self.assertEqual([e["kind"] for e in trail],["param_change"]*4+["object_move"])
        self.assertEqual(trail[-1]["targetName"],"小狐")
        self.assertEqual(trail[-1]["prevY"],2)
        self.assertEqual(self.book()["outbox"][-1]["actions"][0]["args"]["state"]["objects"]["fox"]["tempo"],7)
        self.complete(self.order("upgrade","evolve_resident",resident_id=resident["resident_id"],unread_note="共舞"))
        new, = self.book()["mindStatus"]["residents"]
        self.assertEqual(new["anchor"],resident["anchor"])
        self.assertNotEqual(new["spec_path"],resident["spec_path"])
        self.desk.favorite(dict(self.ids, enabled=True, object=dict(self.obj,stageId="first")))
        self.desk.control(dict(self.ref,action="unpin"))
        self.assertFalse(self.book()["mindStatus"]["residents"])
        self.assertEqual(self.book()["mindStatus"]["granularityByStage"]["first"],"fine")
        self.complete(self.order("second"))
        inherited=self.book()["outbox"][-1]["actions"][0]["args"]["state"]["objects"]["fox"]
        self.assertEqual(inherited["lineage"],["first","second"])
        self.assertEqual(inherited["tempo"],7)
        self.assertIn("共舞",inherited["memory"])
        self.desk.favorite(dict(self.ids,enabled=False,object=dict(self.obj,stageId="first")))
        self.assertEqual(self.book()["mindStatus"]["granularityByStage"]["first"],"coarse")
        self.assertFalse(self.book()["favorites"])
        self.assertFalse(replay_all(self.kernel)["failed"])

    def test_unknown_envelopes_remain_complete_across_throttling(self):
        def gust(ts, force):
            reading = dict(source="paper", kind="wind", target_id="fox", ts=ts,
                           payload=dict(bearing="east", damped=True, pressure=force, pulses=9))
            self.desk.signal(dict(self.ids,reading=reading))
            self.assertEqual(self.kernel.events.read("test")[-1]["data"]["reading"],reading)
            focus = self.kernel.body.read_json("data/habitat/focus.json","test")
            return dict(json.loads(focus["observation"])[2])
        first = gust(0, 2)
        self.assertEqual(first["pressure"],2)
        self.assertEqual(first["pulses"],9)
        self.assertEqual(first,gust(100,4))
        self.assertEqual(first,gust(2999,6))
        suggestion = self.kernel.body.read_json("data/habitat/garden/candidate/wind.json","test")
        self.assertEqual(suggestion,dict(kind="wind",count=3,keys=["bearing","damped","pressure","pulses"]))
        self.assertEqual(gust(3000,7)["pressure"],7)

    def test_pin_during_production_and_unpin_during_upgrade(self):
        ticket = self.order()
        self.desk.control(dict(self.ref,action="pin"))
        resident, = self.book()["mindStatus"]["residents"]
        self.complete(ticket)
        saved = self.kernel.body.read_json(self.book()["mindStatus"]["residents"][0]["spec_path"],"test")
        self.assertEqual(saved["artifact_sha256"],self.package(ticket,"complete")["artifact_sha256"])
        upgrade = self.order("upgrade","evolve_resident",resident_id=resident["resident_id"])
        self.desk.control(dict(self.ref,action="unpin"))
        self.assertRaises(DeskError,self.desk.seal,self.package(upgrade,"draft"))
        self.assertFalse(self.book()["mindStatus"]["residents"])
        self.assertFalse(self.desk.jobs("garden"))

    def test_projection_cannot_substitute_sealed_html(self):
        ticket = self.order()
        path = "data/habitat/deliver.js"
        script = self.kernel.body.read(path,"test").decode()
        self.kernel._evolve(dict(writes={path:"signal.actions[0].args.html='other';\n"+script}))
        self.assertRaises(DeskError,self.desk.seal,self.package(ticket,"draft"))
        self.assertEqual(len(self.book()["outbox"]),1)
        self.assertFalse(self.kernel.body.glob("data/works/bodies/*"))

    def test_model_actions_need_a_commission(self):
        args = dict(stageId="unsafe",html="<p>untested</p>",title="unverified",objects=[self.obj])
        self.kernel.publish("garden","x",[dict(name="stage_work",status="done",args=args)])
        self.assertFalse(self.book()["outbox"])

    def test_signal_recovery_does_not_duplicate_the_journal(self):
        self.complete(self.order())
        write = self.kernel.body.write
        def interrupt(path,*args,**kwargs):
            if path == "data/souls/garden/fox.json":
                raise OSError("interrupted")
            return write(path,*args,**kwargs)
        self.kernel.body.write = interrupt
        self.assertRaises(DeskError,self.send,"param_change",paramKey="tempo",prevValue=2,nextValue=3)
        self.assertTrue(self.kernel.body.exists(COMMIT))
        self.kernel = Kernel(self.root,EchoModel(),evolve=True)
        self.desk = Desk(self.kernel)
        self.assertEqual(self.book()["outbox"][-1]["actions"][0]["args"]["state"]["objects"]["fox"]["tempo"],3)
        self.assertEqual(sum(e["type"]=="paper_signal" for e in self.kernel.events.read("test")),1)
        self.assertFalse(replay_all(self.kernel)["failed"])

    def test_repin_never_rewrites_an_earlier_version(self):
        self.complete(self.order())
        self.desk.control(dict(self.ref,action="pin"))
        first, = self.book()["mindStatus"]["residents"]
        saved = self.kernel.body.read(first["spec_path"],"test")
        self.desk.control(dict(self.ref,action="unpin"))
        self.send("param_change",paramKey="tempo",prevValue=6,nextValue=7)
        self.desk.control(dict(self.ref,action="pin"))
        second, = self.book()["mindStatus"]["residents"]
        self.assertEqual(first["resident_id"],second["resident_id"])
        self.assertGreater(second["revision"],first["revision"])
        self.assertNotEqual(first["spec_path"],second["spec_path"])
        self.assertEqual(saved,self.kernel.body.read(first["spec_path"],"test"))

    def test_passive_desk_still_records_raw_readings(self):
        self.kernel.evolve = False
        self.send("future_control",amount=3)
        event = self.kernel.events.read("test")[-1]
        self.assertEqual(event["type"],"paper_signal")
        self.assertEqual(event["data"]["reading"]["payload"]["amount"],3)
