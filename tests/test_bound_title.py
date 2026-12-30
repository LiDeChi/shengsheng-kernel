"""A bare title cannot justify an effect. An explicit versioned citation can inform this one reply."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.desk import Desk
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

class Reading(EchoModel):
    supports_continuity = True
    def complete(self,messages,tools=None):
        result=super().complete(messages,tools)
        if messages[-1]["content"]=="withdraw":
            return dict(result,continuity=dict(change="forget",quote="withdraw"))
        label="plain"
        if "spray-391" in str(messages): label="read"
        if "ghost-723" in str(messages): label="stale"
        return dict(result,text=label,tool_calls=[dict(id="show",name="open_tab",args=dict(item=label))])

class BoundTitle(unittest.TestCase):
    def test_one_active_work_can_inform_a_paper_effect_without_reenabling_mixed_titles(self):
        root=Path(self.enterContext(TemporaryDirectory()))
        k=Kernel(root,Reading(),evolve=True)
        k.init()
        d=Desk(k)
        def ask(req,user,**sources):
            return d.dispatch(dict(op="turn",mindId=d.mind_id,version=1,sessionId="book",requestId=req,projectId="page",
                                   owner="local",user=user,sources=sources,
                                   surfaceTools=[dict(type="function",function=dict(name="open_tab"))]))
        ask("cut","withdraw")
        row=dict(kind="quoted_work",id="w",work_id="w",manifest_sha256="7"*64,
                 work_version="r7",author_id="example",title="spray-391",question="page",left_to_right=["book"])
        marker="【作品引用 w "+"7"*64+"】\n【用户提问】这份呢？"
        bad=dict(row,title="ghost-723",manifest_sha256="5"*64)
        for rid,user,expected in [("untied","continue","plain"), ("current",marker,"read"), ("later","continue","plain")]:
            data=ask(rid,user,interactions=[dict(kind="open",title="ghost-723")],component=[bad,row])
            self.assertEqual(data["content"],expected)
            self.assertEqual([c["args"] for c in data["toolCalls"]],[dict(item=expected)])
            self.assertFalse(list(k.events.responses("test"))[-1]["assembly_fault"])
        self.assertFalse(replay_all(k)["failed"])
