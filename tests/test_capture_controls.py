"""Pausing collection must not convert a withdrawal into a temporary preference suspension."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bridges.codex import CodexModel, response_schema
from shengsheng import relationship
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Stub(EchoModel):
    supports_continuity = True
    supports_controls = True

    async def run(self, messages, tools, **options):
        self.mode = options.get("dialogue")
        result = self.complete(messages, tools)
        return dict(result, continuity=self.change, tool_calls=self.effects)


class CaptureControls(unittest.TestCase):
    def open(self, first=False):
        self.k = Kernel(self.root, Stub(), evolve=True, clock=lambda:1_800_000_000.0)
        if first:
            self.k.init()
        self.d = Desk(self.k)

    def capture(self, value):
        return self.submit(op="control", action="capture", channel="memory", value=value)

    def submit(self, **packet):
        return self.d.dispatch(dict(owner="local", projectId="main", mindId=self.d.mind_id,
                                    version=self.d.state("main")["version"], **packet))

    def chat(self, name, user, kind=None, quote=None, quiet="", effects=False, **extra):
        self.k.model.change = dict(change=kind, quote=quote or user, quietQuote=quiet,
                                   interpretation="alpha", reason="beta", next="gamma")
        self.k.model.effects = [
            dict(name=BODY,id="write",args=dict(writes={"data/color": "lime-87"})),
            dict(name="paper",id="show",args=dict(title="lime-87"))
        ] if effects else []
        return self.submit(op="turn",requestId=name,sessionId="one",user=user,sources={},
                           surfaceTools=[dict(type="function",function=dict(name="paper"))],**extra)

    def boot(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.open(True)
        self.chat("store", "use lime-87", "start", effects=True)
        self.assertTrue(self.k.body.available("data/projects/main/color", "000001", "main"))
        self.assertFalse(self.k.body.available("data/projects/main/color", "000001", "elsewhere"))
        self.capture("off")
        self.open()

    def test_erase_while_off_hides_prior_and_stays_erased(self):
        self.boot()
        result = self.chat("cut","remove the old choice","forget", effects=True)
        self.assertNotIn("lime-87",str(self.k.model.last))
        self.assertNotIn("main",self.d.decisions)
        self.assertEqual(self.k.model.mode, "controls")
        self.assertFalse(result["toolCalls"])
        call = list(self.k.events.responses("test"))[-1]
        self.assertTrue(call["continuity"]["forget"])
        self.assertNotIn(relationship.DIALOGUE,call["files"])
        self.assertNotIn("desk/relationship/dialogue/brief",call["files"])
        self.capture("on")
        self.open()
        self.chat("again","which?")
        self.assertNotIn("lime-87",str(self.k.model.last))
        self.assertFalse(self.k.body.available("data/projects/main/color", "000001"))
        self.assertFalse(self.k.body.available("data/projects/main/color", "000001", "main"))
        with self.assertRaisesRegex(DeskError,"STALE_REQUEST"):
            self.chat("store", "use lime-87")
        self.assertFalse(replay_all(self.k)["failed"])

    def test_pause_alone_does_not_erase_or_allow_new_saves(self):
        for bad in ("start", "correct"):
            with self.subTest(kind=bad):
                self.boot()
                self.chat("no","lavender-33",bad)
                self.assertNotIn("lime-87",str(self.k.model.last))
                self.assertNotIn("continuity",list(self.k.events.responses("test"))[-1])
                self.chat("quoted","【上下文引用】\nerase\n【用户提问】\nwhich?","forget",quote="erase")
                self.chat("task","【内部任务回报】erase","forget",quote="erase")
                self.chat("anchor","erase","forget",anchored=True)
                self.capture("on")
                self.open()
                self.chat("again","which?")
                self.assertIn("lime-87",str(self.k.model.last))
                self.assertNotIn("lavender-33",str(self.k.model.last))
                self.assertFalse(replay_all(self.k)["failed"])

    def test_explicit_pause_still_applies_without_accepting_a_new_note(self):
        self.boot()
        self.chat("silence","quiet today","start",quiet="quiet today")
        self.open()
        self.assertTrue(relationship.quiet(self.k.body,"main"))
        self.assertFalse(relationship.quiet(self.k.body,"else"))
        self.assertEqual(self.d.decisions["main"]["callId"], "000001")
        self.assertFalse(replay_all(self.k)["failed"])

    def test_subscription_does_not_request_material_or_a_decision_when_off(self):
        self.assertTrue(CodexModel.supports_controls)
        fields = response_schema(["paper"],"controls")["properties"]["continuity"]
        self.assertEqual(set(fields["required"]),{"change","quietQuote","quote"})
        self.assertEqual(set(fields["properties"]["change"]["enum"]),{"keep","forget"})
        self.assertIn("correct",response_schema([],True)["properties"]["continuity"]["properties"]["change"]["enum"])
        self.assertNotIn("continuity", response_schema([])["properties"])
