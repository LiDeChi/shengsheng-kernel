"""A user stop acknowledges precisely one request and never undoes a commit."""
from tempfile import TemporaryDirectory
import unittest

from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel


class DeskStopTest(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.kernel = Kernel(self.root, EchoModel())
        self.kernel.init()
        self.desk = Desk(self.kernel)
        self.scope = dict(mindId=self.desk.mind_id, version=1, projectId="alpha", sessionId="s", requestId="one")

    def stop(self, **changes):
        return self.desk.dispatch(dict(self.scope, op="control", owner="desk", action="cancel") | changes)

    def turn(self, **changes):
        return self.desk.dispatch(dict(self.scope, op="turn", owner="desk", user="试一次", sources={}) | changes)

    def test_early_cancellation_has_a_bound_receipt(self):
        self.assertEqual(self.stop(), dict(self.scope, cancelled=True))
        self.assertEqual(self.stop(), dict(self.scope, cancelled=True))
        with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"):
            self.turn()
        self.assertEqual(self.kernel.model.calls, 0)
        self.turn(projectId="beta")
        self.assertEqual(self.kernel.model.calls, 1)

    def test_late_stop_reports_conflict_and_preserves_exact_reply_after_restart(self):
        reply = self.turn()
        for restarted in (False, True):
            if restarted:
                self.kernel = Kernel(self.root, EchoModel())
                self.desk = Desk(self.kernel)
            with self.assertRaisesRegex(DeskError, "TURN_COMMITTED") as exc:
                self.stop()
            self.assertEqual(exc.exception.status, 409)
            self.assertNotIn(("alpha", "s", "one"), self.desk.cancelled)
            self.assertEqual(self.turn()["manifest"], reply["manifest"])
            recovered = self.desk.dispatch(dict(self.scope, op="state", owner="desk"))
            self.assertEqual(recovered["lastPaperReply"]["content"], reply["content"])
            self.assertEqual(self.kernel.model.calls, 0 if restarted else 1)

    def test_stale_version_and_wrong_owner_cannot_stop_a_turn(self):
        for fields, code in [({"owner": "other"}, "WORKSPACE_MISMATCH"), ({"version": 2}, "STALE_VERSION"),
                             ({"mindId": "other"}, "STALE_MIND")]:
            self.desk.bind_workspace("desk")
            with self.assertRaisesRegex(DeskError, code):
                self.stop(**fields)
        self.turn()
        self.assertEqual(self.kernel.model.calls, 1)
