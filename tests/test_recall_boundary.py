"""Project recall boundaries apply to old request ids and fresh automatic observations alike."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from shengsheng.assembler import OBSERVATION
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from shengsheng.relationship import change

OLD, NEW, LATER = "cedar-70", "steel-79", "mint-48"


class Sample(EchoModel):
    supports_continuity = True
    proposal = None

    async def run(self, messages, tools, **options):
        result = self.complete(messages, tools)
        label = next((word for word in (OLD, NEW, LATER) if word in str(messages)), "clear")
        surface = dict(id="lay",name="offer",args=dict(label=label))
        write = dict(id="body",name=BODY,args=dict(writes={"data/print": label}))
        return dict(result, text="proof "+label, continuity=self.proposal, tool_calls=[surface,write])


class RecallBoundary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.open(first=True)

    def open(self, first=False):
        self.k = Kernel(self.root, Sample(), evolve=True)
        if first:
            self.k.init()
        self.d = Desk(self.k)

    def ask(self, req, user="print", change=None, project="paper", session="s", **extra):
        self.k.model.proposal = change and dict(change=change, quote=user, reason="a choice",
                                                interpretation="this page", next="keep")
        packet = dict(op="turn", requestId=req, sessionId=session, user=user, owner="fixture",
                      mindId=self.d.mind_id, projectId=project, version=1, sources={},
                      surfaceTools=[dict(type="function",function={"name":"offer"})])
        return self.d.dispatch(packet | extra)

    def compare(self, reply, label):
        self.assertEqual(reply["content"], "proof "+label)
        self.assertEqual(reply["toolCalls"][0]["args"]["label"],label)
        call_id = reply["manifest"]["callId"]
        call = self.k.body.read_json(f"calls/{call_id}.json","test")
        self.assertFalse(call["assembly_fault"])
        return json.loads(self.k.body.blob_get(call["files"][OBSERVATION],"test"))

    def automatic(self, *words):
        return dict(sources=dict(history=[dict(role="user", content=w) for w in words],
                            workspace=["title "+w for w in words],
                            environment=["state "+w for w in words], memory=list(words)),
                    desk=[dict(kind="article",id="window",title=".".join(words))])

    def test_fresh_turn_after_change_cannot_rehydrate_old_titles_or_history(self):
        self.ask("a",OLD,"start")
        self.ask("b",NEW,"correct")
        self.open()
        changed = self.ask("c",**self.automatic(OLD, NEW))
        snap = self.compare(changed, NEW)
        self.assertNotIn(OLD, str(snap))
        self.assertNotIn(OLD, str(self.k.model.last))
        self.assertEqual(changed["state"]["recallAfter"],"000002")
        self.ask("d","discard both","forget")
        self.open()
        for req,session in (("e","s"),("f","new")):
            reply = self.ask(req,session=session,**self.automatic(OLD, NEW))
            snap = self.compare(reply,"clear")
            self.assertEqual(reply["state"]["recallAfter"],"000004")
            for word in (OLD,NEW):
                self.assertNotIn(word,str((snap,self.k.model.last)))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_active_request_remains_idempotent_until_corrected(self):
        self.ask("a",OLD,"start")
        original = self.ask("sample")
        self.compare(original, OLD)
        other = self.ask("sample",project="other")
        self.open()
        self.assertEqual(self.ask("sample")["manifest"],original["manifest"])
        self.assertEqual(self.k.model.calls,0)
        self.ask("c",NEW,"correct",session="new")
        self.open()
        self.assertEqual(self.ask("sample", project="other")["manifest"],other["manifest"])
        self.assertEqual(self.k.model.calls,0)
        with self.assertRaisesRegex(DeskError,"STALE_REQUEST"):
            self.ask("sample")
        self.assertEqual(self.k.model.calls,0)
        self.assertEqual(self.ask("c",NEW,session="new")["manifest"]["callId"],"000004")
        self.assertEqual(self.k.model.calls,0)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_old_ordinary_tools_cannot_be_recovered_after_a_withdrawal(self):
        self.ask("a",OLD,"start")
        self.ask("neutral")
        self.ask("d","withdraw my choice","forget",session="new")
        self.open()
        state = self.d.dispatch(dict(op="state", owner="fixture", mindId=self.d.mind_id, projectId="paper",
                                     version=1, requestId="neutral", sessionId="s"))
        self.assertNotIn("lastPaperReply",state)
        for req,text in [("neutral","print"), ("a",OLD)]:
            with self.assertRaisesRegex(DeskError,"STALE_REQUEST"):
                self.ask(req,text)
        self.assertEqual(self.k.model.calls,0)
        self.assertEqual(len(list(self.k.events.responses("test"))),3)

    def test_after_a_cut_new_conversation_survives_without_releasing_old_answers(self):
        self.ask("a",OLD,"start")
        self.ask("b","withdraw","forget")
        self.ask("d",LATER)
        self.open()
        incoming=self.automatic(OLD,LATER)
        incoming["sources"]["history"] += [dict(role="assistant",content="proof "+LATER)]
        snap = self.compare(self.ask("e",**incoming), LATER)
        self.assertNotIn(OLD,str(snap))
        self.assertIn(LATER,str(snap["sources"]["history"]))
        self.compare(self.ask("f",session="other",**incoming),"clear")
        self.compare(self.ask("g",OLD,session="other"),OLD)  # a new explicit message
        self.assertNotIn("recallAfter",self.d.state("elsewhere"))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_starts_that_replace_an_active_choice_expire_the_old_turn(self):
        self.ask("one",OLD,"start")
        self.ask("two",NEW,"start")
        self.open()
        with self.assertRaisesRegex(DeskError,"STALE_REQUEST"):
            self.ask("one",OLD)
        self.assertEqual(self.k.model.calls,0)

    def test_explicit_quote_and_attachment_cannot_supply_the_speakers_words(self):
        proposal = dict(change="forget", quote="erase", quietQuote="later")
        for presented in ("【上下文引用】\nerase later\n\n【用户提问】\nwhy?",
                          "why?\n\n[用户上传文件：x]\n" + "erase later",
                          "why?\n\n[用户附带了文本附件：erase later]",
                          "【上下文引用】\nerase later"):
            with self.subTest(presented=presented):
                self.assertIsNone(change(proposal,presented,{},"000002",1_800_000_000))
        self.assertTrue(change(proposal,"【上下文引用】\nA\n\n【用户提问】\nerase",{},"000003",1_800_000_000)["forget"])

    def test_desk_remains_addressable_and_no_old_title_enters_the_model(self):
        self.ask("a",OLD,"start")
        self.ask("b","withdraw","forget")
        item=dict(id="sample:paper:p-9",kind="sample",instanceId="ink-7",hash="a"*64)
        new=self.ask("c",desk=[dict(item,title=OLD)],sources={"workspace":[OLD]})
        snap=self.compare(new,"clear")
        self.assertEqual(snap["desk"],[item])
        self.assertIn("sample:paper:p-9",str(self.k.model.last))
        self.assertNotIn(OLD,str(snap))
        another=self.ask("d",desk=[dict(item,title=OLD)],anchored=True,sources={"workspace":[OLD]})
        snap=self.compare(another,"clear")
        self.assertFalse(snap["desk"])
        self.assertNotIn("workspace",snap["sources"])
        call=self.k.body.read_json("calls/000004.json","test")
        self.assertNotIn("previous",call["trigger"]["reasons"][0])

    def test_an_unpaired_old_view_cannot_create_or_reorder_history(self):
        self.ask("a",OLD,"start")
        self.ask("b","withdraw","forget")
        self.ask("d","quiet page")
        self.ask("e","moving page")
        incoming=self.automatic(OLD, "moving page","quiet page")
        incoming["sources"]["history"] += [dict(role="user",content="moving page"),
                                          dict(role="assistant",content="proof clear",extra=OLD)]
        snap=self.compare(self.ask("f",**incoming),"clear")
        self.assertNotIn(OLD,str(snap))
        self.assertEqual([x["content"] for x in snap["sources"]["history"]],["moving page","proof clear"])
        missing=self.compare(self.ask("g"),"clear")
        self.assertFalse(missing["sources"]["history"])
        self.assertFalse(replay_all(self.k)["failed"])
