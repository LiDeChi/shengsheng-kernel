"""The legacy native reader needs a live ordinary turn, not a shared input for assembly."""
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from shengsheng.assembler import OBSERVATION
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class WaitingReader(EchoModel):
    def __init__(self):
        super().__init__()
        self.started = [Event(), Event()]
        self.gates = [Event(), Event()]
        self.slots = []

    def complete(self, messages, tools=None):
        slot = self.k.body.read_json(OBSERVATION, "desk")
        self.slots.append(slot)
        idx = len(self.slots) - 1
        if idx < 2:
            self.started[idx].set()
            if not self.gates[idx].wait(6):
                raise TimeoutError()
        if slot.get("requestId") == "fail":
            raise RuntimeError()
        return super().complete(messages, tools)


class SlotTest(unittest.TestCase):
    def test_older_release_cannot_clobber_a_new_live_request(self):
        with TemporaryDirectory() as root:
            model = WaitingReader()
            k = model.k = Kernel(root, model, evolve=True)
            k.init()
            desk = Desk(k)
            common = dict(mindId=desk.mind_id,projectId="proj-default",owner="test",version=1)
            def ordinary(name):
                return desk.dispatch(dict(common,op="turn",user=name,requestId=name,sessionId="native",sources=dict(interactions=[name])))
            def slot():
                return k.body.read_json(OBSERVATION, "desk")
            with ThreadPoolExecutor(2) as pool:
                try:
                    first = pool.submit(ordinary, "first")
                    self.assertTrue(model.started[0].wait(3))
                    self.assertEqual(slot()["requestId"],"first")
                    second = pool.submit(ordinary, "second")
                    self.assertTrue(model.started[1].wait(3))
                    model.gates[0].set()
                    with self.assertRaises(DeskError):
                        first.result(3)
                    self.assertEqual(slot()["requestId"],"second")
                    self.assertEqual(slot()["sources"]["interactions"],["second"])
                finally:
                    for gate in model.gates:
                        gate.set()
                second.result(3)
            self.assertEqual(slot(),{})
            with self.assertRaises(DeskError):
                ordinary("fail")
            self.assertEqual(slot(),{})
            desk.dispatch(dict(common,op="encounter",action="ask",user="private",subject="ideas",
                               baseRevision=0,requestId="secret"))
            self.assertEqual(model.slots[-1],{})
            self.assertEqual(slot(),{})
            self.assertFalse(replay_all(k)["failed"])
            k.body.write_json(OBSERVATION,dict(requestId="stale"),"desk")
            Desk(Kernel(root,model,evolve=True))
            self.assertEqual(slot(),{})
