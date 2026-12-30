"""Host checks for a small, optional, per-object exchange on the paired desk."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Reader(EchoModel):
    supports_continuity = True
    blocked = False

    def complete(self, messages, tools=None):
        self.tools = tools
        response = super().complete(messages, tools)
        if self.blocked:
            self.arrived.set()
            if not self.finish.wait(5):
                raise AssertionError("host did not interrupt")
        return response


class EncounterTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.start(True)

    def start(self, init=False):
        self.model = Reader()
        self.k = Kernel(self.root, self.model, evolve=True)
        if init:
            self.k.init()
        self.desk = Desk(self.k)
        self.scope = dict(projectId="p", owner="one", mindId=self.desk.mind_id, version=1)
        self.base = dict(self.scope, op="encounter", subject="ideas")
        self.save = dict(action="save", requestId="s", baseRevision=0, note="  leave-A⛵  ", presentation="fold")
        self.ask = dict(action="ask", requestId="a", baseRevision=1, user="question-Q")

    def exchange(self, **args):
        return self.desk.dispatch(dict(self.base, **args))

    def conflict(self, code, **args):
        with self.assertRaises(DeskError) as caught:
            self.exchange(**args)
        self.assertEqual(caught.exception.code, code)

    def test_correction_restart_withdrawal_and_retries(self):
        saved = self.exchange(**self.save)
        self.assertEqual(saved["entry"]["revision"], 1)
        result = self.exchange(**self.ask)
        self.assertEqual(set(result), {"projectId","mindId","version","subject","enabled","entry","requestId","callId","model","content"})
        self.assertEqual(self.model.last[-1]["content"],"question-Q")
        self.assertEqual(json.loads(self.model.last[-2]["content"]), dict(saved["entry"],subject="ideas"))
        self.assertIsNone(self.model.tools)
        self.start()
        self.assertEqual(self.exchange(**self.ask), result)
        self.assertEqual(self.model.calls, 0)
        changed = self.exchange(**dict(self.save, baseRevision=1,requestId="edit",note="replace-B", presentation="open"))
        self.conflict("STALE_ENCOUNTER",**self.ask)
        self.assertEqual(self.exchange(**self.save)["entry"],changed["entry"])
        self.start()
        self.exchange(**dict(self.ask,requestId="b",baseRevision=2))
        self.assertIn("replace-B",str(self.model.last))
        self.assertNotIn("leave-A",str(self.model.last))
        self.exchange(action="withdraw",requestId="w",baseRevision=2)
        self.start()
        cleared = self.exchange(**dict(self.ask,requestId="c",baseRevision=3))
        self.assertEqual(cleared["entry"],dict(revision=3,note="",presentation="",at=0))
        self.assertNotIn("replace-B",str(self.model.last))
        self.assertNotIn("leave-A",str(self.model.last))
        self.assertEqual(self.exchange(**self.save)["entry"],cleared["entry"])
        self.assertEqual(replay_all(self.k),dict(calls=3,failed=[],log_chain_ok=True))

    def test_object_project_workbook_and_ordinary_history_boundaries(self):
        self.exchange(**self.save)
        self.k.body.write("data/assemble.js", b'return [{role:"user",content:"program-S"+JSON.stringify(view_events(100))}]', "designer")
        self.exchange(**self.ask)
        self.assertNotIn("program-S", str(self.model.last))
        for p,s in (("p","reading"), ("q","ideas")):
            result = self.exchange(**dict(self.ask,projectId=p,subject=s,requestId="b",baseRevision=0))
            self.assertNotIn("leave-A", str(self.model.last))
            self.assertFalse(result["entry"]["note"])
        self.conflict("WORKSPACE_MISMATCH", action="read", owner="other")
        self.conflict("STALE_MIND", action="read", mindId="other")
        self.start()
        self.assertFalse(self.k.body.glob("desk/history/*"))
        self.assertFalse(self.k.body.glob("outbox/*"))
        self.assertFalse(self.desk.state("p")["traces"])
        self.assertIsNone(self.desk.state("p").get("lastPaperReply"))
        self.assertFalse(self.desk.decisions)
        self.assertEqual(self.desk.state("p")["relationship"]["revision"],0)
        old = dict(self.scope,op="state",sessionId="encounter-ideas",requestId="a")
        self.assertNotIn("lastPaperReply",self.desk.dispatch(old))
        self.desk.dispatch(dict(self.scope,op="turn",requestId="ordinary",user="public",sources={}))
        self.assertIn("program-S",str(self.model.last))
        self.k.wake([dict(project="p",kind="timer")])
        for marker in ("leave-A","question-Q"):
            self.assertNotIn(marker,str(self.k.events.read("test")))
            self.assertNotIn(marker,str(self.model.last))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_exact_envelope_and_duplicate_ids(self):
        for mutation in [dict(version=True),dict(subject="other"),dict(baseRevision=False),dict(added=True),
                         dict(requestId="!"),dict(note=" "*3),dict(note="x"*321),dict(note="\ud800"),
                         dict(presentation="auto"),dict(baseRevision=2**53-1)]:
            self.conflict("INVALID_REQUEST",**dict(self.save, **mutation))
        self.exchange(**self.save)
        self.conflict("REQUEST_CONFLICT", **dict(self.ask,requestId="s"))
        self.conflict("STALE_ENCOUNTER", **dict(self.save,requestId="dup"))
        self.conflict("INVALID_REQUEST", **dict(self.ask,user="a"*2001))
        self.assertEqual(self.model.calls,0)
        self.exchange(**self.ask)
        self.conflict("REQUEST_CONFLICT", **dict(self.ask,user="different"))
        self.conflict("REQUEST_CONFLICT", **dict(self.save,requestId="a",baseRevision=1))
        self.assertEqual(self.model.calls,1)

    def test_disable_hides_material_and_still_allows_withdrawal(self):
        self.exchange(**self.save)
        self.desk.dispatch(dict(self.scope,op="control",action="capture",channel="memory",value="off"))
        self.base.update(version=2)
        self.conflict("MEMORY_DISABLED", **self.ask)
        self.conflict("MEMORY_DISABLED", **self.save)
        self.assertFalse(self.exchange(action="read")["entry"]["note"])
        receipt = self.exchange(action="withdraw",requestId="w",baseRevision=1)
        self.assertEqual(receipt["entry"],dict(revision=2,note="",presentation="",at=0))
        self.assertFalse(receipt["enabled"])
        self.assertEqual(self.model.calls,0)
        self.conflict("STALE_ENCOUNTER",action="withdraw",requestId="again",baseRevision=2)

    def test_partial_or_count_only_permission_never_forwards_the_note(self):
        self.exchange(**self.save)
        for change in [dict(delivery="count"),dict(delivery="brief"),dict(window=0),dict(budget=1)]:
            with self.subTest(change=change):
                _, params = self.k.rules.load("0001","test")
                params["channels"]["memory"].update(change)
                self.base["version"] = int(self.k.rules.set_param("channels",params["channels"],"user"))
                response = self.exchange(action="read")
                self.assertFalse(response["enabled"])
                self.assertFalse(response["entry"]["note"])
                self.conflict("MEMORY_DISABLED",**self.ask)
        self.assertFalse(self.model.calls)
        result = self.exchange(action="withdraw",requestId="w",baseRevision=1)
        self.assertEqual(result["entry"]["revision"],2)

    def test_concurrent_correction_and_stop_discard_late_answers(self):
        self.exchange(**self.save)
        self.model.blocked = True
        for name in ("stop","withdraw"):
            self.model.arrived, self.model.finish = Event(), Event()
            with ThreadPoolExecutor(1) as workers:
                answer = workers.submit(self.exchange, **dict(self.ask, requestId=name))
                self.assertTrue(self.model.arrived.wait(3))
                try:
                    self.exchange(**dict(self.save,subject="reading",requestId="unrelated-"+name,baseRevision=int(name=="withdraw")))
                    self.assertIsNotNone(self.k.active)
                    if name=="stop":
                        self.desk.dispatch(dict(self.scope,op="control",action="cancel",sessionId="encounter-ideas",requestId=name))
                    else:
                        self.exchange(action="withdraw",requestId="w",baseRevision=1)
                    self.assertIsNone(self.k.active)
                finally:
                    self.model.finish.set()
                with self.assertRaisesRegex(DeskError,"PREEMPTED"):
                    answer.result(3)
        self.assertFalse(self.k.body.glob("calls/*.json"))
        self.assertFalse(self.desk.receipts)
