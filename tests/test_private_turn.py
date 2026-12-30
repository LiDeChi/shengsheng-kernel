"""Real Desk / assembly / immutable replay, with an in-memory model and clock."""
import json
import tempfile
import threading
import unittest

from shengsheng import relationship
from shengsheng.body import BodyError
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Conversation(EchoModel):
    def complete(self, messages, tools=None):
        result = super().complete(messages, tools)
        self.tools = tools
        result["text"] = json.dumps(dict(reply="继续看搬迁记录", hypothesis="可能关心迁移", reason="用户纠正了关注点"),
                                    ensure_ascii=False)
        return result


class PrivateTurnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 100
        self.start(True)
        self.save = dict(kind="save", material="旧城区-private-827", correction="关心搬走的人", edits="林某在西街",
                         quietUntil=120000)
        self.control("save", 0, self.save)

    def start(self, init=False):
        self.k = Kernel(self.tmp.name, Conversation(), clock=lambda: self.now, evolve=True)
        if init:
            self.k.init()
        self.desk = Desk(self.k)
        self.desk.bind_workspace("one")
        self.base = dict(projectId="alpha", mindId=self.desk.mind_id, version=1)

    def control(self, key, base, change):
        with self.k.lock:
            self.desk.control(dict(self.base, op="control", action="relationship", requestId=key,
                                   baseRevision=base, change=change))

    def ask(self, key="ask", **kwargs):
        return self.desk.turn(dict(self.base, requestId=key, sessionId="relationship", relationshipRevision=1,
                                   user="接着聊", desk=[], surfaceTools=[], sources={}, free=False, anchored=False) | kwargs)

    def test_unconfirmed_private_reply_never_enters_retry_index(self):
        self.ask()
        call = self.k.body.path("calls/000001.json")
        edited = json.loads(call.read_bytes())
        edited["model"] = "unconfirmed"
        call.write_text(json.dumps(edited))
        self.start()
        self.assertNotIn(("alpha", "ask"), self.desk.receipts)
        self.assertFalse(self.desk.state("alpha")["traces"])

    def test_restart_correction_receipt_and_no_history(self):
        self.k.body.write("data/assemble.js", b'return ["identity"]', "mind")
        self.k._install("later", "once", due=100, project="alpha")
        self.assertIsNone(self.k.tick())
        self.start()
        result = self.ask()
        self.assertEqual(result["manifest"]["relationshipRevision"], 1)
        self.assertEqual(result["content"], "继续看搬迁记录")
        self.assertIsNone(self.k.model.tools)
        self.assertEqual(self.k.model.last[-1]["content"], "接着聊")
        data = json.loads(self.k.model.last[-2]["content"])
        self.assertEqual(data["edits"], "林某在西街")
        self.assertEqual(data["correction"], "关心搬走的人")
        self.assertIsNone(data["previous"])
        self.assertFalse(self.k.body.glob("desk/history/*"))
        self.assertFalse(self.k.body.glob("outbox/*"))
        self.assertEqual(self.ask()["content"], result["content"])
        self.assertEqual(self.k.model.calls, 1)
        self.start()
        self.ask("resume")
        self.assertEqual(json.loads(self.k.model.last[-2]["content"])["previous"],
                         dict(hypothesis="可能关心迁移", reason="用户纠正了关注点", callId="000001"))
        self.assertEqual(replay_all(self.k)["failed"], [])
        self.now = 121
        self.assertTrue(self.k.tick())

    def test_quiet_is_scoped_and_does_not_consume_the_timer(self):
        self.k._install("a", "once", due=100, project="alpha")
        self.k._install("b", "once", due=100, project="beta")
        self.assertTrue(self.k.tick())
        wake = [e for e in self.k.events.read("desk") if e["type"] == "wake"][-1]
        self.assertEqual([r["trigger"] for r in wake["data"]["reasons"]], ["b"])
        self.k.say("我主动回来")
        self.assertTrue(self.k.tick())
        self.assertIsNone(self.k.tick())
        self.now = 121
        self.assertTrue(self.k.tick())
        self.assertIsNone(self.k.tick())

    def test_public_history_survives_private_turn_and_restart(self):
        self.desk.turn(dict(self.base, requestId="first", user="普通甲", sources={}))
        self.ask()
        self.start()
        answer = self.desk.turn(dict(self.base, requestId="last", user="普通乙", sources={}))
        self.assertNotIn("relationship", answer["state"])
        self.assertEqual([t["requestId"] for t in answer["state"]["traces"]], ["last", "first"])
        call = self.k.body.read_json("calls/000003.json", "desk")
        self.assertEqual(call["trigger"]["reasons"][0]["previous"], "desk/history/000001.json")

    def test_resume_after_response_before_saving_judgment(self):
        write = self.k.body.write_json
        def interrupted(path, data, *args, **kwargs):
            if path.startswith("desk/relationship/") and "decision" in data:
                raise OSError("power loss")
            return write(path, data, *args, **kwargs)
        self.k.body.write_json = interrupted
        with self.assertRaises(OSError):
            self.ask()
        self.start()
        self.assertEqual(self.ask()["content"], "继续看搬迁记录")
        self.assertEqual(self.k.model.calls, 0)
        self.ask("again")
        self.assertEqual(json.loads(self.k.model.last[-2]["content"])["previous"]["callId"], "000001")

    def test_withdraw_blocks_stale_retry_and_private_sources(self):
        self.ask()
        path, = self.k.body.glob("desk/relationship/*.json")
        self.assertNotIn("private-827", str(self.k.events.read("desk")))
        self.assertNotIn("搬迁记录", str(self.k.events.read("desk")))
        self.assertFalse(self.desk.state("beta")["relationship"]["material"])
        with self.assertRaises(DeskError):
            self.ask(projectId="beta")
        with self.assertRaises(DeskError):
            self.desk.bind_workspace("two")
        self.control("revoke", 1, {"kind": "withdraw"})
        self.start()
        self.control("save", 0, self.save)
        self.assertTrue(self.desk.state("alpha")["relationship"]["withdrawn"])
        self.assertTrue(relationship.quiet(self.k.body))
        with self.assertRaisesRegex(DeskError, "STALE_RELATIONSHIP"):
            self.ask()
        for rel in (path, "calls/000001.json", "blobs/secret", "data/../" + path):
            with self.assertRaises(BodyError):
                self.k.body.script_path(rel)
        self.k.body.write("data/assemble.js", ('return [{role:"user",content:view_file("' + path + '")}]').encode(), "mind")
        self.desk.turn(dict(self.base, requestId="public", user="普通消息", sources={}))
        self.assertNotIn("private-827", str(self.k.model.last))
        self.assertNotIn("林某", str(self.k.model.last))
        self.assertIn("private record", str(self.k.model.last))
        self.assertEqual(replay_all(self.k)["failed"], [])

    def test_invalid_scopes_and_script_failure(self):
        for mismatch in (dict(relationshipRevision=True), dict(relationshipRevision=0), dict(sessionId="other"),
                         dict(sources=dict(history=["wrong"])), dict(surfaceTools=[{}]), dict(user=["photo"])):
            with self.subTest(mismatch=mismatch), self.assertRaises(DeskError):
                self.ask(**mismatch)
        self.k.body.write("data/assemble.js", b'throw Error("bad step")', "mind")
        self.ask()
        self.assertIn("private-827", self.k.model.last[-2]["content"])
        self.assertEqual(self.k.model.last[-1]["content"], "接着聊")
        self.assertEqual(replay_all(self.k)["failed"], [])

    def test_explicit_cancel_is_bound_to_request_and_session(self):
        started, release = threading.Event(), threading.Event()
        original = self.k.model.complete
        def delayed(messages, tools=None):
            started.set()
            release.wait(5)
            return original(messages, tools)
        self.k.model.complete = delayed
        request = dict(self.base, sessionId="s", requestId="turn", user="test", sources={}, surfaceTools=[])
        def cancel(**changes):
            with self.k.lock:
                self.desk.control(dict(request,action="cancel") | changes)
        cancel(requestId="early")
        with self.assertRaisesRegex(DeskError,"TURN_CANCELLED"):
            self.desk.turn(dict(request,requestId="early"))
        errors = []
        def run():
            try:
                self.desk.turn(request)
            except DeskError as exc:
                errors.append(exc.code)
        worker = threading.Thread(target=run)
        worker.start()
        try:
            self.assertTrue(started.wait(5))
            cancel(sessionId="other")
            self.assertIsNotNone(self.k.active)
            cancel()
            self.assertIsNone(self.k.active)
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(errors, ["PREEMPTED"])
        self.assertFalse(self.k.body.glob("calls/*.json"))
        self.assertFalse(self.k.body.glob("outbox/*"))

    def test_withdraw_while_inference_is_running(self):
        started, release = threading.Event(), threading.Event()
        original = self.k.model.complete
        def delayed(messages, tools=None):
            started.set()
            release.wait(5)
            return original(messages, tools)
        self.k.model.complete = delayed
        errors = []
        def run():
            try:
                self.ask()
            except DeskError as exc:
                errors.append(exc.code)
        worker = threading.Thread(target=run)
        worker.start()
        try:
            self.assertTrue(started.wait(5))
            self.control("withdraw", 1, {"kind": "withdraw"})
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(errors, ["PREEMPTED"])
        self.assertFalse(self.k.body.glob("calls/*.json"))
        self.assertIsNone(relationship.decision(self.k.body, "alpha", 1))
