"""A spoken correction must retire the note, its derivatives, and its pending work."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import BodyError
from shengsheng.desk import Desk
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Instrument(EchoModel):
    supports_continuity = True
    proposal = action = None
    paths = ()

    async def run(self, messages, tools, *, read, **kw):
        self.seen = []
        for path in self.paths:
            try:
                self.seen.append(read(path))
            except (BodyError, ValueError):
                self.seen.append(None)
        reply = self.complete(messages, tools)
        if self.action:
            reply["tool_calls"] = [dict(name=BODY, id="test", args=self.action)]
        return dict(reply, continuity=self.proposal)


class Revocation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = 1800000000.0
        self.n = 0
        self.restart(initial=True)
        self.assertTrue(self.k.tick())

    def restart(self, initial=False):
        self.model = Instrument()
        self.k = Kernel(self.root, self.model, evolve=True, clock=lambda:self.clock)
        if initial:
            self.k.init(autonomous=True)
        self.d = Desk(self.k)

    def say(self, text="go", change=None, action=None, project="atlas", session="day", paths=()):
        self.n += 1
        self.model.proposal = change and dict(change=change, quote=text, interpretation="one", reason="told", next="continue")
        self.model.action, self.model.paths = action, paths
        self.d.turn(dict(mindId=self.d.mind_id, projectId=project, sessionId=session, requestId=str(self.n),
                         version=self.d.state(project)["version"], sources={}, user=text))
        return str(self.model.last)

    def accept(self, label="olive-51", **fields):
        self.say(label, "start", dict(writes={"index/tag":label,"data/result":label}, **fields))
        self.model.action = None

    def test_revision_ends_access_to_both_original_and_derived_material(self):
        self.accept()
        paths = ("index/tag", "index/atlas/tag", "data/result")
        visible = self.say(action=dict(writes={"index/secondary":"second-71"}), paths=paths)
        self.assertIn("olive-51", visible)
        self.assertEqual(self.model.seen, ["olive-51"] * 3)
        self.assertIn("second-71", self.say())
        self.assertNotIn("olive-51", self.say(project="b"))
        self.say("sage-15","correct",session="night")
        self.restart()
        visible = self.say(paths=paths+("index/secondary",),session="night")
        self.assertIn("sage-15", visible)
        self.assertNotIn("olive-51", visible)
        self.assertNotIn("second-71", visible)
        self.assertEqual(self.model.seen,[None]*4)
        self.say("remove", "forget")
        self.restart()
        visible = self.say(session="night")
        for text in ["olive-51", "sage-15", "second-71"]:
            self.assertNotIn(text, visible)
        self.assertNotIn("previous", list(self.k.events.responses("desk"))[-1]["trigger"]["reasons"][0])
        self.assertFalse(replay_all(self.k)["failed"])

    def test_explicit_correction_also_prevents_the_old_timer_reaching_a_handler(self):
        self.accept(next_timer_s=7, timer_id="cue")
        self.k._evolve(dict(writes={"data/on_signal.js":'return {writes:{"data/run":"stale"},wake:true}'}), project="atlas")
        self.say("withdraw","forget")
        self.clock += 8
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertFalse((self.root/"data/projects/atlas/run").exists())
        self.assertEqual(self.model.calls,0)
        self.accept("new-61", next_timer_s=9, timer_id="cue")
        self.clock += 10
        self.restart()
        self.assertTrue(self.k.tick())
        self.assertEqual(self.model.calls,1)
        self.assertFalse(self.k.tick())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_approved_file_never_becomes_a_shared_seed_or_enters_a_signal(self):
        self.say("moss-419", "start", dict(writes={"data/identity.md":"moss-419"}))
        self.assertFalse((self.root/"data/projects/atlas/identity.md").exists())
        self.say(action=dict(writes={"index/key":"derivative-41"}))
        self.k._evolve(dict(writes={"data/on_signal.js":'return {writes:{"data/echo":read("index/key")}}'}),project="atlas")
        self.k.on_signal(dict(project="atlas"))
        self.assertFalse((self.root/"data/projects/atlas/echo").exists())
        self.assertNotIn("derivative-41",self.say(project="other"))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_older_material_stays_retired_when_new_basis_reuses_an_address(self):
        self.accept(next_timer_s=3, timer_id="cue")
        self.k._evolve(dict(writes={"index/unrelated":"keep-428"}),project="atlas")
        self.say("stop", "forget")
        self.accept("bright-381", next_timer_s=25, timer_id="cue")
        self.clock += 5
        self.restart()
        self.assertFalse(self.k.tick())
        visible = self.say(paths=("index/tag","data/result"))
        self.assertEqual(self.model.seen,["bright-381"]*2)
        self.assertNotIn("olive-51",visible)
        self.assertIn("keep-428",visible)
        self.say("withdraw","forget")
        self.clock += 30
        self.restart()
        self.assertFalse(self.k.tick())
        visible = self.say()
        self.assertIn("keep-428",visible)
        self.assertNotIn("bright-381",visible)

    def test_already_queued_timer_is_detached_after_correction(self):
        self.accept(next_timer_s=2, timer_id="cue")
        timer = next(t for t in self.k.body.read_json("wake/triggers.json","test") if t.get("due"))
        # First another project occupies the only permitted batch.
        self.k._evolve(dict(next_timer_s=1, timer_id="early"),project="book")
        path = "wake/triggers.json"
        self.k.set_triggers(list(reversed(self.k.body.read_json(path, "test"))), "kernel")
        self.clock += 4
        self.assertTrue(self.k.tick())
        pending = self.k.body.read_json("wake/state.json","test")["pending"]
        self.assertEqual([t["trigger"] for t in pending], [timer["id"]])
        self.say("blue","correct")
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls, 0)
        self.assertFalse(self.k.body.read_json("wake/state.json","test")["pending"])

    def test_interrupted_publication_keeps_every_reader_out(self):
        self.accept()
        self.say("remove", "forget")
        self.restart()
        class Cut(BaseException): pass
        bind = self.k.body.bind
        def lose_publication(path, basis):
            if path == "index/atlas/tag" and basis:
                raise Cut
            bind(path, basis)
        self.k.body.bind = lose_publication
        with self.assertRaises(Cut):
            self.accept("private-24")
        self.restart()
        self.assertEqual((self.root/"index/atlas/tag").read_text(), "private-24")
        self.say(paths=("index/tag","data/result"))
        self.assertEqual(self.model.seen,[None,None])
        self.assertNotIn("olive-51",str(self.model.last))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_no_overwrite_of_independent_program_or_note(self):
        self.k._evolve(dict(writes={"index/tag":"other-66"}), project="atlas")
        self.accept()
        self.assertEqual((self.root/"index/atlas/tag").read_text(),"other-66")
        receipt = [e["data"] for e in self.k.events.read("test") if e["type"]=="action_result"][-1]
        self.assertIn("error",receipt)
        self.assertFalse(receipt["written"])
        self.assertIn("other-66",self.say())

    def test_reconfirm_after_a_neutral_output_can_update_the_same_file(self):
        self.accept()
        self.say("retire", "forget")
        path = self.root / "data/projects/atlas/result"
        self.say(action=dict(writes={"data/result":"neutral"}))
        self.assertEqual(path.read_text(), "neutral")
        self.restart()
        self.say("new-418", "start", dict(writes={"index/tag":"new-418"}))
        self.assertIn("new-418", self.say(action=dict(writes={"data/result":"new-418"})))
        self.assertEqual(path.read_text(), "new-418")
        self.restart()
        self.say(paths=("data/result",))
        self.assertEqual(self.model.seen, ["new-418"])
        self.assertFalse(replay_all(self.k)["failed"])

    def test_anonymous_ticks_and_memory_off_cannot_use_decision_files(self):
        self.accept(next_timer_s=2)
        self.model.paths=("index/tag","data/result")
        self.clock += 4
        self.assertTrue(self.k.tick())
        self.assertNotIn("olive-51",str(self.model.last))
        self.assertEqual(self.model.seen,[None,None])
        self.d.control(dict(action="capture",channel="memory",value="off",mindId=self.d.mind_id,version=1))
        self.restart()
        self.assertNotIn("olive-51",self.say(paths=("data/result",)))
        self.assertEqual(self.model.seen,[None])
