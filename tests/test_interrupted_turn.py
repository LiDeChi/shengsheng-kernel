"""A superseded turn is terminal, even if its response never returns to the client."""
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import threading
import unittest

from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel, BODY
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Drawing(EchoModel):
    supports_continuity = True

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete(self, messages, tools=None):
        result = super().complete(messages, tools)
        cue = messages[-1]["content"]
        if cue == "withdraw":
            return dict(result, continuity=dict(change="forget",quote=cue))
        if cue == "change":
            self.entered.set()
            if not self.release.wait(8):
                raise AssertionError("missing release")
            note = dict(change="correct",quote=cue,interpretation="hue",reason="user correction",next="draw")
            action = dict(id="draw",name=BODY,args=dict(writes={"data/tint":"wet"}))
            return dict(result,continuity=note,tool_calls=[action])
        return result


class InterruptedTurn(unittest.TestCase):
    def open(self, first=False):
        self.k = Kernel(self.root, Drawing(), evolve=True)
        if first:
            self.k.init()
        self.d = Desk(self.k)

    def turn(self, key, text):
        return self.d.dispatch(dict(owner="demo",projectId="proj-default",sessionId="page",
                                    mindId=self.d.mind_id,version=1,op="turn",requestId=key,user=text,sources={}))

    def test_stale_correction_does_not_return_after_withdrawal_or_service_stop(self):
        for interrupted_by in ("withdraw","shutdown"):
            with self.subTest(interrupted_by=interrupted_by), TemporaryDirectory() as root:
                self.root = root
                self.open(first=True)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(self.turn,"old","change")
                    try:
                        self.assertTrue(self.k.model.entered.wait(8))
                        with self.assertRaisesRegex(DeskError,"BUSY"):
                            self.turn("old","change")
                        if interrupted_by == "withdraw":
                            self.turn("erase","withdraw")
                        else:
                            self.d.stop()
                    finally:
                        self.k.model.release.set()
                    with self.assertRaisesRegex(DeskError, "PREEMPTED"):
                        pending.result(timeout=8)
                self.open()
                self.k.model.release.set()
                with self.assertRaisesRegex(DeskError,"TURN_CANCELLED|STALE_REQUEST"):
                    self.turn("old","change")
                self.assertEqual(self.k.model.calls,0)
                self.assertFalse(self.k.body.exists("data/tint"))
                self.assertFalse(self.d.decisions)
                self.turn("new","change")
                self.assertEqual(self.k.model.calls,1)
                self.assertEqual(self.k.body.read("data/tint","test"), b"wet")
                self.assertEqual(self.d.decisions["proj-default"]["quote"], "change")
                self.assertFalse(replay_all(self.k)["failed"])
