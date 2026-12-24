import tempfile
import time
import unittest

from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from shengsheng.sandbox import SandboxFault, run_signal_script


class SandboxTest(unittest.TestCase):
    def test_repair(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        kernel = Kernel(tmp.name, EchoModel())
        kernel.init()
        body = kernel.body
        version = kernel.rules.head("kernel")
        body.write("data/input", b"good", "mind")
        good = b"return [{role:'user',content:view_file('data/input')}]"
        for code, expected in [(good, "good"), (b"while(true){}", "timeout"), (good, "good")]:
            body.write("data/assemble.js", code, "mind")
            start = time.monotonic()
            self.assertTrue(kernel.wake([]))
            if expected == "timeout":
                self.assertLess(time.monotonic() - start, 0.1)
            self.assertIn(expected, kernel.model.last[0]["content"])
            self.assertEqual(kernel.rules.head("kernel"), version)
        body.path("data/input").unlink()
        body.path("data/assemble.js").unlink()
        self.assertEqual([r["failed"] for r in body.ledger_rows() if r["op"] == "sandbox"], [False, True, False])
        self.assertEqual(replay_all(kernel)["failed"], [])

    def test_signal(self):
        self.assertEqual(run_signal_script("return {state:signal}", 2, {}, None), {"state": 2})
        with self.assertRaises(SandboxFault):
            run_signal_script("return {writes:{'data/../rules/x':'x'}}", {}, {}, None)
