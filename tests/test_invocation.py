"""Only the current host-issued body tool may read or stage an action."""
from tempfile import TemporaryDirectory
import unittest

from shengsheng.desk import Desk
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Probe(EchoModel):
    async def run(self, messages, tools, *, read, evolve, record, **options):
        self.handles = read, evolve, record
        result = self.complete(messages, tools)
        result["tool_calls"] = [dict(name=BODY, id="unsolicited", args=dict(writes={"data/seen": "yes"}))]
        return result


class InvocationTest(unittest.TestCase):
    def setUp(self):
        self.model = Probe()
        self.k = Kernel(self.enterContext(TemporaryDirectory()), self.model, evolve=True)
        self.k.init()

    def test_private_and_commission_have_no_callbacks_or_mutation(self):
        desk = Desk(self.k)
        scope = dict(mindId=desk.mind_id, version=1, projectId="proj-default")
        desk.control(dict(scope, action="relationship", requestId="consent", baseRevision=0,
                          change=dict(kind="save", material="synthetic", correction="", edits="", quietUntil=0)))
        reply = desk.turn(dict(scope, sessionId="relationship", requestId="turn", user="test",
                               relationshipRevision=1, sources={}, desk=[], surfaceTools=[], free=False, anchored=False))
        self.assertEqual(reply["toolCalls"], [])
        self.assertEqual(self.model.handles[:2], (None, None))
        self.assertTrue(self.k.wake([dict(kind="commission", text="isolated")]))
        self.assertEqual(self.model.handles[:2], (None, None))
        self.assertFalse(self.k.body.exists("data/seen"))
        self.assertEqual(replay_all(self.k)["failed"], [])

    def test_callbacks_expire_at_commit_and_unoffered_actions_are_ignored(self):
        self.k.say("one")
        self.assertTrue(self.k.tick())
        read, evolve, record = self.model.handles
        for callback, arg in [(read, "data/seen"), (evolve, {"writes": {"index/leak":"x"}}),
                              (record, {"phase": "request", "request": {}})]:
            with self.assertRaisesRegex(RuntimeError, "expired"):
                callback(arg)
        self.assertEqual(self.k.body.read("data/seen", "test"), b"yes")
        self.assertFalse(self.k.body.exists("index/leak"))
        self.k.evolve = False
        self.k.say("two")
        self.assertTrue(self.k.tick())
        self.assertEqual(self.model.handles[:2], (None, None))
        self.assertEqual(sum(e["type"] == "action_result" for e in self.k.events.read("test")), 1)
        self.assertEqual(len(self.k.body.window(60, "model")), 2)
        self.assertEqual(replay_all(self.k)["failed"], [])
