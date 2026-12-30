"""A resume is never a retry. A new user authorization can offer one fresh opportunity."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel, BODY
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Waiting(EchoModel):
    hold = False

    def __init__(self):
        super().__init__()
        self.ready, self.release = Event(), Event()

    def complete(self, messages, tools=None):
        old = self.hold
        result = super().complete(messages, tools)
        if old:
            self.ready.set()
            if not self.release.wait(12):
                raise RuntimeError("interrupt did not arrive")
        name = "old" if old else "fresh"
        action = dict(writes={"data/"+name:name})
        return dict(result, tool_calls=[dict(name=BODY,id="x",args=action)])


class Choice(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = 1800000000
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=3))
        self.start(first=True)

    def start(self, first=False):
        self.model = Waiting()
        self.k = Kernel(self.root,self.model,clock=lambda:self.clock,evolve=True)
        if first:
            self.k.init(autonomous=True)
        self.d = Desk(self.k)

    def control(self, action=None, **extra):
        packet = dict(op="state",projectId="proj-default",owner="local")
        if action:
            packet.update(op="control",mindId=self.d.mind_id,version=int(self.k.rules.head("test")),action=action)
        return self.d.dispatch(packet | extra)

    def interrupt(self, wait=True):
        self.model.hold = True
        self.addCleanup(self.model.release.set)
        future = self.pool.submit(self.k.tick)
        self.assertTrue(self.model.ready.wait(4))
        state = self.control("pause")
        self.assertTrue(state["paused"])
        self.assertRegex(state.get("interruptedWake") or "", "^[0-9a-f]{32}$")
        if wait:
            self.model.release.set()
            self.assertFalse(future.result(5))
        return state["interruptedWake"],future

    def reopen(self, key):
        state = self.control("resumeWake",wakeId=key)
        self.assertFalse(state["paused"])
        self.assertNotIn("interruptedWake",state)

    def result(self, key):
        self.assertFalse((self.root/"data/old").exists())
        self.assertEqual((self.root/"data/fresh").read_text(),"fresh")
        self.assertFalse(list((self.root/"inbox").glob("*")))
        self.assertNotIn(key,str(self.model.last))
        events = self.k.events.verified("test")
        self.assertEqual(sum(e["type"]=="model_response" for e in events),1)
        self.assertEqual(sum(e["type"]=="action_result" for e in events),1)
        self.assertNotIn("user_message",[e["type"] for e in events])
        self.assertNotIn(key,str(events))
        reasons = [e["data"]["reasons"][0] for e in events if e["type"]=="wake"]
        self.assertEqual([r["kind"] for r in reasons],["initial","resumed"])
        self.assertNotEqual(reasons[0]["claim"],reasons[1]["claim"])
        self.assertFalse(self.k.tick())
        self.start()
        self.assertFalse(self.k.tick())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_only_deliberate_resume_can_start_a_new_wake_after_restart(self):
        key,_ = self.interrupt()
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.control()["interruptedWake"],key)
        self.reopen(key)
        self.start()
        self.assertTrue(self.k.tick())
        self.result(key)

    def test_unfinished_response_cannot_consume_the_new_choice(self):
        key,future = self.interrupt(False)
        before = self.k.body.read_json("wake/state.json","test")
        self.assertNotIn("claim",before)
        self.assertEqual(key,self.control("pause")["interruptedWake"])
        self.reopen(key)
        self.model.hold=False
        self.assertTrue(self.k.tick())
        self.model.release.set()
        self.assertFalse(future.result(4))
        self.result(key)

    def test_default_resume_keeps_old_cancellation_final(self):
        key,_ = self.interrupt()
        self.control("resume")
        self.start()
        self.assertFalse(self.k.tick())
        with self.assertRaises(DeskError):
            self.reopen(key)
        self.assertNotIn("interruptedWake",self.control("pause"))
        self.control("resume")
        self.assertFalse(self.k.tick())

    def test_choice_only_on_original_project_and_active_version(self):
        key,_ = self.interrupt()
        self.assertNotIn("interruptedWake",self.control(projectId="another"))
        self.assertNotIn("interruptedWake",self.d.state("proj-default",public=True))
        for extra in [dict(projectId="other"),dict(version=True),dict(wakeId="e"*32),dict(mindId="other"),
                      dict(version=2),dict(untrusted=True),dict(wakeId=None),dict(wakeId=key+"9")]:
            with self.subTest(extra=list(extra)), self.assertRaises(DeskError):
                self.control("resumeWake",**(dict(wakeId=key)|extra))
        self.assertTrue(self.control()["paused"])
        self.control("capture",channel="memory",value="off")
        self.control("undo")
        self.assertNotIn("interruptedWake",self.control())
        with self.assertRaises(DeskError):
            self.reopen(key)
        self.assertFalse(self.k.tick())

    def test_rule_change_outside_the_desk_expires_the_offer(self):
        key,_ = self.interrupt()
        self.k.rules.set_param("recent_events_n", 3, "user")
        self.start()
        self.assertNotIn("interruptedWake", self.control())
        with self.assertRaises(DeskError):
            self.reopen(key)
        self.assertFalse(self.k.tick())

    def test_rule_change_after_acceptance_expires_unsent_work(self):
        key,_ = self.interrupt()
        self.reopen(key)
        self.k.rules.set_param("recent_events_n", 3, "user")
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls, 0)

    def test_null_id_is_not_an_explicit_request_even_inside_the_host(self):
        self.control("pause")
        with self.assertRaises(DeskError):
            self.d.control(dict(projectId="proj-default", version=1, mindId=self.d.mind_id,
                                action="resumeWake", wakeId=None))
        self.assertTrue(self.control()["paused"])

    def test_two_interleaved_pages_and_lost_receipt(self):
        key,_ = self.interrupt()
        self.start()
        def authorize():
            try:
                self.reopen(key)
                return True
            except DeskError:
                return False
        self.assertEqual(sum(self.pool.map(lambda _: authorize(),range(2))),1)
        self.start()
        self.assertNotIn("interruptedWake",self.control())
        with self.assertRaises(DeskError):
            self.reopen(key)
        self.assertTrue(self.k.tick())
        self.result(key)

    def test_withdrawal_overrides_pending_or_unconsumed_permission(self):
        key,_ = self.interrupt()
        self.reopen(key)
        self.control("veto")
        self.start()
        self.assertFalse(self.k.tick())
        self.assertNotIn("interruptedWake",self.control())
        with self.assertRaises(DeskError):
            self.reopen(key)

    def test_budget_and_quiet_are_still_applied(self):
        key,_ = self.interrupt()
        self.control("relationship",requestId="quiet",baseRevision=0,
                     change=dict(kind="save",material="x",correction="",edits="",quietUntil=(self.clock+5)*1000))
        self.reopen(key)
        self.start()
        self.assertFalse(self.k.tick())
        self.clock += 6
        guard = self.k.body.read_json("meta/guard.json","designer")
        guard["budget"]["max_model_calls"] = 1
        self.k.body.write_json("meta/guard.json",guard,"designer")
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,0)
        self.clock += guard["budget"]["window_s"] + 1
        self.assertTrue(self.k.tick())
        self.result(key)
