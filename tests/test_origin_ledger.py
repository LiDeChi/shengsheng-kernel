from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import Body, BodyError
from shengsheng.contracts import PROTECTED_DIRS
from shengsheng.events import LOG, EventLog
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel


class OriginLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = 1
        self.body = Body(tmp.name, clock=lambda: self.now)

    def test_origin(self):
        log = EventLog(self.body)
        for actor in ("mind", "sandbox"):
            with self.assertRaises(BodyError):
                self.body.read("data/x", actor, origin="human")
            with self.assertRaises(BodyError):
                self.body.write("data/x", b"x", actor, origin="human")
            with self.assertRaises(BodyError):
                log.append("signal", {}, actor, origin="human")
        with self.assertRaises(BodyError):
            self.body.append(LOG, b"{}", "mind")
        self.assertEqual(log.append("signal", {}, "mind")["origin"], "self")
        self.assertEqual(self.body.ledger_rows()[-1]["origin"], "env")
        self.assertEqual(log.append("signal", {}, "user")["origin"], "human")
        self.assertTrue(log.verify("kernel"))

    def test_protected(self):
        for directory in PROTECTED_DIRS:
            with self.assertRaises(BodyError):
                self.body.write(f"data/../{directory}/x", b"x", "unknown")
        pain = "sys/pain.jsonl"
        with self.assertRaises(BodyError):
            self.body.append(pain, b"", "kernel", origin="self")
        with self.assertRaises(BodyError):
            self.body.append(pain, b"", "user")
        with self.assertRaises(BodyError):
            self.body.write(pain, b"", "kernel")
        self.body.append(pain, b"{}\n", "kernel", origin="human")

    def test_recovery(self):
        self.body.write("data/x", b"ok", "mind")
        self.body.write("data/x.tmp", b"partial", "mind")
        reopened = Body(self.body.root)
        self.assertFalse(reopened.exists("data/x.tmp"))
        self.assertEqual(reopened.read("data/x", "kernel"), b"ok")

    def test_kernel_accounting(self):
        kernel = Kernel(self.body.root, EchoModel())
        kernel.init()
        kernel.rules.set_param("recent_events_n", 3, "mind")
        kernel.say("hello")
        kernel.tick()
        events = kernel.events.read("kernel")
        self.assertEqual(events[-1]["origin"], "self")
        self.assertEqual(events[1]["origin"], "self")
        model, = kernel.body.window(60, "model")
        self.assertGreater(model["wall_ms"], 0)
        self.assertGreaterEqual(model["cpu_ms"], 0)

    def test_ledger(self):
        body = self.body
        body.write("data/x", b"x", "unknown")
        self.now += 1
        body.read("data/x", "kernel")
        for op in ("sandbox", "model"):
            started = body.timer()
            body.meter("mind", op, op, 0, started=started, prompt_tokens=3, completion_tokens=2)
        self.assertEqual(len(body.window(1)), 3)
        self.assertEqual(body.window(1, "model")[0]["completion_tokens"], 2)
        self.assertEqual([r["origin"] for r in body.ledger_rows()], ["self", "env", "self", "self"])
        for row in body.ledger_rows():
            for field in ("bytes", "wall_ms", "cpu_ms", "prompt_tokens", "completion_tokens"):
                self.assertGreaterEqual(row[field], 0)
