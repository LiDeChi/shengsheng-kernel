"""An accepted cancellation must outlive the client and a process restart."""
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class DurableStop(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.open(first=True)
        self.ref = dict(owner="demo", mindId=self.d.mind_id, version=1,
                        projectId="paper", sessionId="leaf", requestId="unseen-73")

    def open(self, first=False):
        self.k = Kernel(self.root, EchoModel())
        if first:
            self.k.init()
        self.d = Desk(self.k)

    def stop(self, **changes):
        return self.d.dispatch(dict(self.ref, op="control", action="cancel") | changes)

    def turn(self, **changes):
        return self.d.dispatch(dict(self.ref, op="turn", user="a synthetic question", sources={}) | changes)

    def records(self):
        return [e for e in self.k.events.verified("test") if e["type"] == "desk_cancel"]

    def test_acknowledged_stop_survives_restart_in_its_original_scope_only(self):
        ack = self.stop()
        self.open()
        with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"):
            self.turn()
        self.assertEqual(self.k.model.calls, 0)
        self.assertEqual(self.stop(), ack)
        event, = self.records()
        self.assertEqual(event["origin"], "human")
        self.assertEqual(set(event["data"]), {"digest"})
        self.assertRegex(event["data"]["digest"], r"^[0-9a-f]{64}$")
        self.turn(projectId="elsewhere")
        self.turn(sessionId="facing")
        self.turn(requestId="explicit-new")
        self.assertEqual(self.k.model.calls, 3)
        self.assertEqual(replay_all(self.k), dict(calls=3, failed=[], log_chain_ok=True))

    def test_process_loss_immediately_after_record_does_not_reopen_request(self):
        append = self.k.events.append
        def cut(*args, **kwargs):
            append(*args, **kwargs)
            raise ConnectionResetError("reply lost")
        with patch.object(self.k.events,"append",cut):
            with self.assertRaises(ConnectionResetError):
                self.stop()
        self.open()
        self.assertTrue(self.stop()["cancelled"])
        with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"):
            self.turn()
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.k.model.calls, 0)

    def test_oldest_stop_does_not_expire_after_a_burst(self):
        self.stop()
        for n in range(1024):
            self.stop(requestId=f"later-{n}")
        with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"):
            self.turn()
        self.open()
        with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"):
            self.turn()
        self.assertEqual(self.k.model.calls, 0)

    def test_refused_or_uncommitted_stop_cannot_cancel_another_request(self):
        with self.assertRaisesRegex(DeskError, "STALE_MIND"):
            self.stop(mindId="another")
        with patch.object(self.k.events,"append",side_effect=OSError("no receipt")):
            with self.assertRaises(OSError):
                self.stop()
        self.assertEqual(self.records(), [])
        self.turn()
        with self.assertRaisesRegex(DeskError, "TURN_COMMITTED"):
            self.stop()
        self.assertEqual(self.k.model.calls, 1)
