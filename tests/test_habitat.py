"""Seed-level invariants. The paired regression is separate and requires real models."""
import tempfile
import unittest

from shengsheng.desk import Desk, DeskError, valid_reading
from shengsheng.kernel import Kernel, split_pending
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class HabitatTest(unittest.TestCase):
    project = "proj-default"

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.kernel = Kernel(root.name, EchoModel(), evolve=True)
        self.kernel.init()
        self.desk = Desk(self.kernel)
        self.ids = dict(projectId=self.project, mindId=self.desk.mind_id, version=1)
        self.desk.control(dict(self.ids, action="share", value="on"))

    def window(self, stage, *types):
        events = [dict(scene="slider", tMs=i, type=t, sceneMs=500, target="gain", value=i)
                  for i, t in enumerate(types)]
        w = dict(kind="stage", stageId=stage, revision=1, at=200, windowMs=1000,
                 granularity="fine", events=events)
        self.desk.signal(dict(self.ids, component=[w]))
        return self.desk.state(self.project)["mindStatus"]

    def deliver(self, name, requested=True, **args):
        self.kernel.publish(self.project, str(self.kernel.events.seq), [dict(name=name,args=args)], requested)
        return self.desk.state(self.project)

    def test_lens(self):
        s = self.window("a", "interact", "morph", "anchor_select", "tune", "dwell")
        self.assertEqual(s["granularity"], "coarse")
        self.assertFalse(self.kernel.tick())
        self.assertEqual(self.kernel.model.calls, 0)
        self.assertRaises(DeskError, self.window, "a", "creator_tune")
        self.window("a", "backtrack")
        s = self.window("a", "backtrack", "hesitation")
        self.assertEqual(s["granularityByStage"]["a"], "fine")
        self.assertEqual(s["listener"][:2], ["data/habitat/focus.json#L1-L40", "data/habitat/residents.json#L1-L80"])
        for _ in range(2):
            self.assertEqual(self.window("b", "dwell")["granularityByStage"]["a"], "fine")
        self.assertEqual(self.window("b", "dwell")["granularityByStage"]["a"], "coarse")
        self.assertEqual(self.window("b", "draft_abort", "draft_abort")["granularityByStage"]["b"], "fine")
        self.assertEqual(self.window("a", "retry_loop", "retry_loop")["granularityByStage"]["a"], "fine")
        self.assertTrue(self.kernel.tick())
        self.assertFalse(self.kernel.body.exists("sys/pain.jsonl"))
        self.assertFalse(replay_all(self.kernel)["failed"])

    def test_event_contract(self):
        base = dict(kind="stage", stageId="sample", at=10, windowMs=1000, granularity="normal", revision=1)
        event = dict(type="dwell", tMs=1000, scene="menu", sceneMs=400)
        self.assertTrue(valid_reading(dict(base, events=[event])))
        for field in event:
            incomplete = {key:value for key,value in event.items() if key != field}
            self.assertFalse(valid_reading(dict(base, events=[incomplete])))
        for extra in [dict(tMs=1001), dict(extra="test"), dict(extra=90), dict(value="private")]:
            self.assertFalse(valid_reading(dict(base, events=[event | extra])))

        for kind in ("unknown_control","future_gesture"):
            reading = dict(source="paper", kind=kind, target_id="hero", ts=500, payload=dict(position=1))
            self.assertTrue(valid_reading(reading))
            self.assertFalse(valid_reading(dict(reading, payload={"extra": [1]})))
            self.desk.signal(dict(self.ids, reading=reading))
            self.assertEqual(self.kernel.events.read("test")[-1]["data"]["reading"], reading)

    def test_overlapping_dwell_requests(self):
        def focus(stage, at, duration):
            event = dict(type="dwell", scene="main", tMs=duration, sceneMs=duration)
            w = dict(kind="stage", stageId=stage, revision=1, at=at, windowMs=12000,
                     granularity="coarse", events=[event])
            self.desk.signal(dict(self.ids, component=[w]))
            return self.kernel.body.read_json("data/habitat/focus.json", "test")["activeStageId"]
        self.assertEqual(focus("work", 100, 9000), "work")
        self.assertEqual(focus("other", 9100, 450), "work")
        self.assertEqual(focus("other", 21100, 450), "other")

    def test_delivery(self):
        obj = dict(object_id="hero",kind="character",name="Observer",appearance="green")
        work = dict(stageId="scene", title="Lab", html="<button>Try</button>", objects=[obj])
        state = self.deliver("stage_work", **work)
        self.assertEqual(state["outbox"][0]["actions"][0]["args"]["permanence"], "ephemeral")
        self.assertFalse(state["favorites"])
        self.desk.favorite(dict(self.ids, enabled=True, object=dict(obj,stageId="scene")))
        self.desk.control(dict(self.ids, action="pin", stageId="scene",object_id="hero"))
        first, = self.desk.state(self.project)["mindStatus"]["residents"]
        for _ in range(25):
            self.assertEqual(self.window("other", "interact", "dwell")["residents"], [first])
        next_state = self.deliver("evolve_resident", resident_id=first["resident_id"], anchor=dict(slot="top",order=9))
        second, = next_state["mindStatus"]["residents"]
        self.assertEqual(second["revision"], 2)
        self.assertEqual(first["anchor"], second["anchor"])
        self.assertNotEqual(first["spec_path"], second["spec_path"])
        self.assertFalse(self.desk.state("different")["mindStatus"]["residents"])
        self.assertTrue(self.kernel.tick())
        self.assertIn("Observer", str(self.kernel.model.last))
        self.assertFalse(replay_all(self.kernel)["failed"])
        self.desk.signal(dict(self.ids,layout_feedback=dict(action="dismiss",targetId="scene")))
        self.assertFalse(self.deliver("stage_work", False, **work)["outbox"])
        self.desk.favorite(dict(self.ids, enabled=False, object=dict(obj,stageId="scene")))
        self.assertFalse(self.kernel.body.glob("data/collection/*.json"))
        self.assertEqual(self.desk.state(self.project)["mindStatus"]["residents"], [second])

    def test_channel_delivery(self):
        self.window("canvas", "tune")
        self.deliver("adjust_channel", channel="component", budget=0, reason="compact")
        self.kernel.on_signal(dict(project=self.project, upward_signal={"request":"investigate"}))
        self.assertTrue(self.kernel.tick())
        messages = str(self.kernel.model.last)
        self.assertIn("investigate", messages)
        self.assertNotIn("canvas", messages)
        self.desk.control(dict(self.ids, version=2, action="undo", targetId="2"))
        self.kernel.on_signal(dict(project=self.project, upward_signal={"request":"investigate"}))
        self.assertTrue(self.kernel.tick())
        self.assertIn("canvas", str(self.kernel.model.last))
        self.assertFalse(replay_all(self.kernel)["failed"])

    def test_channel_undo(self):
        for channel in ["history","memory"]:
            self.deliver("adjust_channel", channel=channel, budget=120, reason="compact")
        self.desk.control(dict(self.ids, version=3, action="undo", targetId="2"))
        rules = self.desk.state(self.project)["rules"]
        self.assertEqual(rules["history"]["budget"], 6000)
        self.assertEqual(rules["memory"]["budget"], 120)

    def test_background_batch_preserves_intent(self):
        common = dict(project=self.project)
        request = dict(kind="signal", signal=dict(common, upward_signal={"request":"research"}))
        window = dict(kind="signal", signal=dict(common, component=[]))
        batch, rest = split_pending([window, window, request], 8192)
        self.assertEqual(batch, [window, window])
        self.assertEqual(rest, [request])
        self.assertEqual(split_pending([request, window], 8192), ([request], [window]))
