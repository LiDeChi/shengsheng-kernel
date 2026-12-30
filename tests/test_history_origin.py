"""History carries independent user words across a cut, never unrelated mixed output."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from shengsheng.assembler import OBSERVATION
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Sheet(EchoModel):
    supports_continuity = True

    def complete(self,messages,tools=None):
        original = super().complete(messages,tools)
        ink = "seam-502" if "seam-502" in str(messages) else "plain"
        action = dict(name=BODY,id="draw",args=dict(writes={"data/swatch":ink},next_timer_s=5))
        return dict(original,text="private proof "+ink,continuity=self.proposal,tool_calls=[action] if self.write else [])


class HistoryOrigin(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.start(True)

    def start(self,first=False):
        self.k=Kernel(self.root,Sheet(),evolve=True)
        if first:
            self.k.init()
        self.d=Desk(self.k)

    def chat(self, key, text="continue", change=None, *, session="book", project="p",
             quote=None, clue=None, history=(), write=False, **extra):
        self.k.model.proposal=change and dict(change=change,quote=quote or text,interpretation=quote or text,
                                              reason="confirmed",next="consider",clue=clue or quote or text)
        self.k.model.write=write
        out=self.d.dispatch(dict(op="turn",owner="demo",mindId=self.d.mind_id,version=1,projectId=project,
                                  sessionId=session,requestId=key,user=text,sources=dict(history=list(history)),**extra))
        return out

    def model(self):
        return str(self.k.model.last)

    def observed(self):
        info=list(self.k.events.responses("test"))[-1]
        return json.loads(self.k.body.blob_get(info["files"][OBSERVATION],"test"))

    def test_independent_source_and_new_question_survive_correction_and_withdrawal(self):
        independent = "I measured seam-502."
        first=self.chat("first",independent)
        self.chat("a","cobalt-12","start",session="glass")
        self.chat("follow-a","cobalt-12 repeat")
        self.chat("b","tan-91","correct",session="glass")
        self.start()
        origin=dict(role="user",content=independent)
        history=[dict(origin,sourceCall=first["manifest"]["callId"],sourceRequest="first"),dict(role="assistant",content=first["content"]),
                 dict(role="user",content="cobalt-12 repeat"),dict(role="assistant",content="private proof plain")]
        self.chat("proof",history=history,write=True)
        self.assertEqual(self.observed()["sources"]["history"],[origin])
        self.assertNotIn("cobalt-12",self.model())
        self.assertIn("tan-91",self.model())
        self.assertEqual(first["manifest"]["independentInput"],dict(projectId="p",sessionId="book",
                         requestId="first",sha256=sha256(independent.encode()).hexdigest()))
        self.chat("forget","drop the tint","forget",session="glass")
        self.start()
        self.chat("proof2",history=history,write=True)
        self.assertEqual(self.observed()["sources"]["history"],[origin])
        self.assertEqual((self.root/"data/projects/p/swatch").read_text(),"seam-502")
        self.assertNotIn("cobalt-12",self.model())
        self.assertNotIn("tan-91",self.model())
        self.assertNotIn(first["content"],self.model())
        self.chat("other","why?",session="glass",history=history)
        self.assertNotIn("seam-502",self.model())
        with self.assertRaisesRegex(DeskError,"STALE_REQUEST"):
            self.chat("first",independent)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_earlier_ordinary_answer_cannot_be_recovered_into_an_old_tab(self):
        self.chat("open","texture","start")
        self.chat("old","sometime")
        self.chat("cut","remove","forget",session="glass")
        self.start()
        result=self.d.dispatch(dict(op="state",owner="demo",mindId=self.d.mind_id,version=1,projectId="p",
                                    sessionId="book",requestId="old"))
        self.assertNotIn("lastPaperReply",result)
        self.chat("ask",history=[dict(role="user",content="sometime")])
        self.assertNotIn("sometime",self.model())
        self.assertNotIn("previous",list(self.k.events.responses("test"))[-1]["trigger"]["reasons"][0])

    def test_pinning_a_question_to_a_passage_does_not_reopen_old_history(self):
        self.chat("first","a pressed violet")
        self.chat("new","navy","start")
        self.chat("gone","remove","forget")
        self.start()
        self.chat("point","this?",anchored=True,history=[dict(role="user",content="a pressed violet",
                  sourceCall="000001",sourceRequest="first")])
        self.assertNotIn("a pressed violet",self.model())
        self.assertEqual(self.observed()["sources"]["history"],[])
        self.assertFalse(replay_all(self.k)["failed"])

    def test_old_exception_requires_the_original_receipt_and_unedited_input(self):
        self.chat("mine","violet")
        self.chat("other","violet",session="glass")
        self.chat("remove","drop","forget")
        self.start()
        row=dict(role="user",content="violet",sourceCall="000001",sourceRequest="mine")
        for i, item in enumerate([dict(role="user",content="violet"),dict(row,sourceCall="000002"),
                                  dict(row,sourceRequest="other"),dict(row,content="changed")]):
            self.chat(f"denied-{i}", history=[item])
            self.assertEqual(self.observed()["sources"]["history"],[])
        self.chat("mine-again",history=[row,row])
        self.assertEqual(self.observed()["sources"]["history"],[dict(role="user",content="violet")])

    def test_capture_disabled_cannot_be_granted_retroactively(self):
        self.chat("drop","remove","forget")
        self.d.control(dict(action="capture",channel="history",value="off",mindId=self.d.mind_id,version=1))
        payload=self.d.dispatch(dict(op="turn",owner="demo",mindId=self.d.mind_id,version=2,projectId="p",
                                    sessionId="book",requestId="quiet",user="quiet lavender",sources={}))
        self.assertTrue(payload["manifest"]["historyDisabled"])
        self.d.control(dict(action="undo",mindId=self.d.mind_id,version=2))
        self.start()
        self.chat("return",history=[dict(role="user",content="quiet lavender"),
                  dict(role="assistant",content=payload["content"])])
        self.assertEqual(self.observed()["sources"]["history"],[])
        self.assertNotIn("quiet lavender",self.model())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_one_turn_quote_does_not_reappear_via_both_history_roles_notes_or_a_timer(self):
        self.chat("erase","drop","forget")
        quote="【上下文引用】\nseam-502\n【用户提问】\nwhat is this?"
        replied=self.chat("quote",quote,write=True)
        self.assertIn("seam-502",self.model())
        self.assertFalse((self.root/"data/projects/p/swatch").exists())
        self.assertFalse(any("due" in t for t in self.k.body.read_json("wake/triggers.json","test")))
        self.start()
        self.chat("later",history=[dict(role="user",content=quote),dict(role="assistant",content=replied["content"])])
        self.assertNotIn("seam-502",self.model())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_clipping_a_new_proposal_cannot_persist_partial_consent(self):
        for msg in ["A card showed seam-502, leave nothing.", "今天不作约定，纸签上是 seam-502。"]:
            with self.subTest(text=msg):
                self.root = Path(self.enterContext(TemporaryDirectory()))
                self.start(True)
                first=self.chat("card",msg,"start",quote="seam-502",write=True)
                self.assertFalse(first["manifest"].get("independentInput"))
                self.assertFalse((self.root/"data/projects/p/swatch").exists())
                self.start()
                self.chat("later",history=[dict(role="user",content=msg),dict(role="assistant",content=first["content"])])
                self.assertNotIn("seam-502",self.model())
                self.assertFalse(replay_all(self.k)["failed"])

    def test_two_separately_authorized_notes_survive_only_their_own_revisions(self):
        def note(subject,action,revision,request,**params):
            return self.d.dispatch(dict(op="encounter",owner="demo",projectId="p",mindId=self.d.mind_id,version=1,
                action=action,requestId=request,baseRevision=revision,subject=subject,**params))
        self.k.model.write,self.k.model.proposal=False,None
        note("reading","save",0,"r1",note="seam-502",presentation="open")
        note("ideas","save",0,"a1",note="cobalt-12",presentation="fold")
        self.assertEqual(note("reading","ask",1,"ask1",user="here")["content"],"private proof seam-502")
        self.assertNotIn("cobalt-12",self.model())
        note("ideas","save",1,"a2",note="tan-91",presentation="fold")
        self.chat("p1","red-9","start")
        self.chat("p2","release","forget")
        self.start()
        self.k.model.write,self.k.model.proposal=False,None
        note("ideas","ask",2,"ask2",user="here")
        self.assertIn("tan-91",self.model())
        self.assertNotIn("seam-502",self.model())
        self.assertNotIn("cobalt-12",self.model())
        note("ideas","withdraw",2,"a3")
        self.start()
        self.k.model.write,self.k.model.proposal=False,None
        note("ideas","ask",3,"ask3",user="here")
        self.assertNotIn("tan-91",self.model())
        self.assertNotIn("cobalt-12",self.model())
        self.assertEqual(note("reading","ask",1,"ask4",user="here")["content"],"private proof seam-502")
        self.assertNotIn("tan-91",self.model())
        self.assertNotIn("red-9",self.model())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_first_clipped_correction_cannot_grant_future_actions(self):
        words="This page contained seam-502, and I did not select it."
        self.chat("old",words,"correct",quote="seam-502",write=True)
        self.assertFalse(self.d.decisions)
        self.assertFalse((self.root/"data/projects/p/swatch").exists())
        self.start()
        self.chat("later",history=[dict(role="user",content=words)],write=True)
        self.assertEqual((self.root/"data/projects/p/swatch").read_text(),"plain")
        self.assertNotIn("seam-502",self.model())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_an_unconfirmed_passive_interpretation_never_becomes_executable(self):
        self.k.evolve=False
        self.chat("q","That was seam-502 in a story.","correct",quote="seam-502",clue="a woven account")
        self.chat("passive")
        self.assertIn("a woven account", self.model())
        self.assertNotIn("seam-502", self.model())
        self.start()
        self.chat("r",write=True)
        self.assertNotIn("seam-502",self.model())
        self.assertNotIn("a woven account",self.model())
        self.assertEqual((self.root/"data/projects/p/swatch").read_text(),"plain")
        self.assertFalse(replay_all(self.k)["failed"])

    def test_a_rejected_clip_cannot_serve_as_consent_for_another_clip(self):
        self.chat("clip","Not the old sample.","start",quote="old sample")
        self.start()
        self.chat("next","Do not file seam-502 from this sheet.","correct",quote="seam-502",write=True)
        self.assertFalse(self.d.decisions)
        self.assertFalse((self.root/"data/projects/p/swatch").exists())
        self.start()
        self.chat("later",write=True)
        self.assertNotIn("seam-502",self.model())
        self.assertEqual((self.root/"data/projects/p/swatch").read_text(),"plain")
        self.assertFalse(replay_all(self.k)["failed"])

    def test_disputed_choice_cannot_authorize_either_the_old_or_the_clipped_replacement(self):
        self.chat("start","keep seam-502","start",write=True)
        self.chat("dispute","Change it. I haven't chosen linen.","correct",quote="linen",write=True)
        self.assertFalse(self.d.decisions)
        self.start()
        self.chat("later",write=True)
        self.assertNotIn("seam-502",self.model())
        self.assertNotIn("linen",self.model())
        self.assertEqual((self.root/"data/projects/p/swatch").read_text(),"plain")
        self.assertFalse(replay_all(self.k)["failed"])
