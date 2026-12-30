"""Recovery is a new human decision, never an implicit retry of an old answer."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bridges.codex import CodexModel
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all
from tests.test_resume_choice import Waiting


class Deferred(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = 1800000000
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=2))
        self.restart(init=True)

    def restart(self, init=False, model=None, paired=True):
        self.model = model or Waiting()
        self.k = Kernel(self.root, self.model, clock=lambda:self.now, evolve=True)
        if init:
            self.k.init(autonomous=True)
        self.d = Desk(self.k) if paired else None

    def post(self, op="state", **fields):
        scope = dict(owner="local",projectId="proj-default",op=op)
        if op!="state" or "requestId" in fields:
            scope.update(mindId=self.d.mind_id, version=int(self.k.rules.head("test")))
        return self.d.dispatch(scope | fields)

    def control(self, action, **fields):
        return self.post("control",action=action,**fields)

    def offer(self):
        state = self.post(wakeChoices=True)
        self.assertFalse(state["paused"])
        self.assertNotIn("interruptedWake",state)
        key = state.get("deferredWake")
        self.assertRegex(key or "",r"^[0-9a-f]{32}$")
        self.assertNotIn(key,str(self.k.events.read("test")))
        self.assertNotIn(key,str(self.post()))
        self.assertNotIn(key,str(self.d.state("proj-default",public=True)))
        return key

    def timeout(self):
        with patch.object(self.model,"complete",side_effect=TimeoutError):
            self.assertFalse(self.k.tick())
        return self.offer()

    def preempt(self, private=False, release=True):
        model = self.model
        model.hold = True
        self.addCleanup(model.release.set)
        future = self.pool.submit(self.k.tick)
        self.assertTrue(model.ready.wait(4))
        model.hold = False
        if private:
            state = self.post("encounter",subject="ideas",action="ask",requestId="one",baseRevision=0,user="临时小笺")
        else:
            state = self.post("turn",sessionId="home",requestId="one",user="合成原话",sources={})
        key = self.offer()
        self.assertNotIn(key, str(state))
        if release:
            model.release.set()
            self.assertFalse(future.result(4))
        return key, future

    def test_user_first_new_number_only_after_explicit_choice(self):
        key,_ = self.preempt()
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertEqual(key,self.offer())
        self.control("resumeWake",wakeId=key)
        self.restart()
        self.assertTrue(self.k.tick())
        self.assertFalse(self.k.tick())
        self.assertNotIn(key,str(self.model.last))
        self.assertNotIn("合成原话",str(self.model.last))
        self.assertFalse((self.root/"data/old").exists())
        events = self.k.events.verified("test")
        causes = [e["data"]["reasons"][0] for e in events if e["type"]=="wake"]
        self.assertEqual([r["kind"] for r in causes],["initial","desk_turn","resumed"])
        self.assertNotEqual(causes[0]["claim"],causes[2]["claim"])
        self.assertNotIn(key,str(events))
        self.assertEqual(replay_all(self.k),dict(log_chain_ok=True,calls=2,failed=[]))

    def test_private_turn_and_late_finish_cannot_reinstate_discarded_work(self):
        key,old = self.preempt(private=True,release=False)
        self.control("dismissWake",wakeId=key)
        self.model.release.set()
        self.assertFalse(old.result(4))
        self.restart()
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        self.assertFalse(self.k.tick())
        self.assertFalse((self.root/"data/old").exists())
        with self.assertRaises(DeskError):
            self.control("resumeWake",wakeId=key)

    def test_unrelated_timer_survives_timeout_and_dismissal(self):
        self.k._evolve({"next_timer_s":5},project="other")
        key = self.timeout()
        self.restart()
        self.control("resume",projectId="other")
        self.assertEqual(key,self.offer())
        self.now += 6
        self.assertTrue(self.k.tick())
        self.assertTrue((self.root/"data/projects/other/fresh").exists())
        self.assertNotIn(key,str(self.model.last))
        self.assertEqual(key,self.offer())
        self.control("dismissWake",wakeId=key)
        self.assertFalse(self.k.tick())
        self.assertTrue(self.k.grant)

    def test_no_cross_scope_hints_and_both_buttons_have_one_winner(self):
        key = self.timeout()
        self.assertNotIn("deferredWake", self.post(projectId="elsewhere"))
        for fields in [dict(wakeChoices=1),dict(wakeChoices=True,requestId="a",sessionId="x"),
                       dict(wakeChoices=True,projectId="beta")]:
            try:
                self.assertNotIn(key,str(self.post(**fields)))
            except DeskError:
                pass
        for action in ("resumeWake","dismissWake"):
            for extra in [dict(projectId="beta"),dict(mindId="other"),dict(wakeId=key+"e"),
                          dict(version=True),dict(other=True),dict(wakeId=None)]:
                with self.subTest(action=action,extra=list(extra)), self.assertRaises(DeskError):
                    self.control(action, **(dict(wakeId=key)|extra))
        def decide(action):
            try:
                self.control(action,wakeId=key)
                return action
            except DeskError:
                return None
        winners = list(filter(None,self.pool.map(decide,("dismissWake","resumeWake"))))
        self.assertEqual(len(winners),1)
        self.restart()
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        self.assertEqual(bool(self.k.tick()),winners==["resumeWake"])
        self.assertFalse(self.k.tick())

    def test_pause_replaces_number_and_still_requires_explicit_recovery(self):
        key = self.timeout()
        paused = self.control("pause")
        active = paused["interruptedWake"]
        self.assertNotEqual(active,key)
        self.assertTrue(paused["paused"])
        self.restart()
        for action in ("resumeWake","dismissWake"):
            with self.assertRaises(DeskError):
                self.control(action, wakeId=key)
        with self.assertRaises(DeskError):
            self.control("dismissWake",wakeId=active)
        self.assertEqual(self.post()["interruptedWake"],active)
        self.control("resume")
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        self.assertFalse(self.k.tick())

    def change_back(self):
        v = self.k.rules.head("test")
        self.k.rules.set_param("recent_events_n",8,"user")
        self.k.rules.checkout(v,"user","original settings")
        self.restart()

    def test_version_round_trip_cannot_revive_a_number(self):
        key = self.timeout()
        self.change_back()
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        with self.assertRaises(DeskError):
            self.control("resumeWake",wakeId=key)

    def test_version_round_trip_cannot_revive_committed_but_unsent_work(self):
        key = self.timeout()
        self.control("resumeWake",wakeId=key)
        self.change_back()
        self.assertFalse(self.k.tick())
        self.assertFalse(self.model.calls)

    def test_accepted_timeout_or_pause_will_not_chain(self):
        key = self.timeout()
        self.control("resumeWake",wakeId=key)
        self.restart()
        with patch.object(self.model,"complete",side_effect=TimeoutError):
            self.assertFalse(self.k.tick())
        self.restart()
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        self.assertNotIn("interruptedWake",self.control("pause"))
        self.control("resume")
        self.assertFalse(self.k.tick())

    def test_approval_is_still_subject_to_quiet_and_budget(self):
        key = self.timeout()
        self.control("relationship",requestId="quiet",baseRevision=0,
                     change=dict(kind="save",material="x",correction="",edits="",quietUntil=(self.now+5)*1000))
        self.control("resumeWake",wakeId=key)
        self.assertFalse(self.k.tick())
        self.now += 6
        self.k.body.meter("mind","model","synthetic",0,prompt_tokens=2000000)
        self.assertFalse(self.k.tick())
        self.now += 86401
        self.assertTrue(self.k.tick())
        self.assertFalse(self.k.tick())

    def test_veto_remains_final(self):
        key = self.timeout()
        self.control("veto")
        self.restart()
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        with self.assertRaises(DeskError):
            self.control("resumeWake",wakeId=key)
        self.assertFalse(self.k.tick())

    def test_authenticated_cli_formal_timeout_is_recoverable_after_restart(self):
        self.restart(model=CodexModel(),paired=False)
        ok = subprocess.CompletedProcess([],0,"Logged in using ChatGPT","")
        with patch("bridges.codex.subprocess.run",side_effect=[ok,subprocess.TimeoutExpired("synthetic",150)]) as run:
            self.assertFalse(self.k.tick())
            self.assertEqual(run.call_count,2)
        self.restart()
        self.offer()

    def test_cli_login_check_timeout_never_becomes_resume(self):
        self.restart(model=CodexModel(),paired=False)
        with patch("bridges.codex.subprocess.run",side_effect=subprocess.TimeoutExpired("synthetic",10)) as run:
            self.assertFalse(self.k.tick())
            self.assertEqual(run.call_count,1)
        self.restart()
        self.assertNotIn("deferredWake",self.post(wakeChoices=True))
        self.assertFalse(self.k.grant)
        self.assertFalse(self.k.tick())

    def async_cli_stops(self, signed_in):
        self.restart(model=CodexModel())
        call = Mock(pid=12345, wait=AsyncMock(), communicate=AsyncMock(side_effect=TimeoutError()))
        login = Mock(returncode=0, communicate=AsyncMock(return_value=(b"Logged in using ChatGPT",b"")))
        steps = [login,call] if signed_in else [call]
        with patch("bridges.codex.asyncio.create_subprocess_exec",side_effect=steps) as launch, \
                patch("bridges.codex.os.killpg") as cancel:
            self.assertFalse(self.k.tick())
            self.assertEqual(launch.await_count,len(steps))
            cancel.assert_called_once()
            call.wait.assert_awaited_once()
        self.restart()
        self.assertFalse(self.k.tick())

    def test_paired_driver_login_timeout_is_final(self):
        self.async_cli_stops(False)
        self.assertNotIn("deferredWake", self.post(wakeChoices=True))
        self.assertFalse(self.k.grant)

    def test_paired_driver_only_offers_again_after_model_timeout(self):
        self.async_cli_stops(True)
        key = self.offer()
        self.control("resumeWake",wakeId=key)
        self.assertTrue(self.k.tick())
        self.assertFalse(self.k.tick())

    def test_pause_version_round_trip_cannot_revive_choice(self):
        self.timeout()
        key = self.control("pause")["interruptedWake"]
        self.change_back()
        self.assertNotIn("interruptedWake",self.post())
        with self.assertRaises(DeskError):
            self.control("resumeWake",wakeId=key)

    def test_plain_resume_wont_cancel_a_committed_replacement(self):
        self.control("resumeWake",wakeId=self.timeout())
        self.control("resume",projectId="beta")
        self.restart()
        self.assertTrue(self.k.tick())
        self.assertFalse(self.k.tick())
