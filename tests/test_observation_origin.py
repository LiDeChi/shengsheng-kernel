"""After an edit only structural observations or a currently cited work may cross the desk boundary."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bridges.desk_protocol import after_change
from shengsheng.assembler import OBSERVATION
from shengsheng.desk import Desk
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

GONE = "copper-M3Q5"
KEPT = "BASALT-54"


class Inks(EchoModel):
    supports_continuity = True

    def complete(self, messages, tools=None):
        result = super().complete(messages, tools)
        user = messages[-1]["content"]
        if user in ("save", "forget"):
            decision = dict(change="start" if user=="save" else "forget",quote=user,
                            interpretation=GONE,reason="local",next="respond")
            return dict(result, continuity=decision)
        ink = GONE if GONE in str(messages) else "clear"
        return dict(result, text=ink, tool_calls=[dict(name=BODY,id="ink",args=dict(writes={"data/output": ink}))])


class ObservationOrigin(unittest.TestCase):
    def test_stale_fields_do_not_reach_the_assembly_or_write(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        k = Kernel(root,Inks(),evolve=True)
        k.init()
        d = Desk(k)
        def submit(name, **sources):
            return d.turn(dict(mindId=d.mind_id,version=1,user=name,sources=sources,sessionId="room",
                               requestId=name,projectId="proj-default",free=True,
                               desk=[dict(kind="component",id="paper",title=GONE)]))
        submit("save")
        submit("forget")
        k = Kernel(root,Inks(),evolve=True)
        d = Desk(k)
        sources = dict(
            interactions=[dict(kind="open", title=GONE), GONE,
                          dict(name="interactions", kind="component", type="open", id="paper", at=17, extra=GONE)],
            component=[dict(kind="quoted_work",id="paper",title=GONE,manifest_sha256="a"*64),
                       dict(kind="checklist",instanceId="paper",hash="ab716",total=2,
                            checkedOrdinals=[1],numbering="序号从1开始",memo=GONE),
                       dict(softwareId="book",revision=4,ifMatch="123",metrics=dict(value=12,memo=GONE))],
            tools=[dict(tool="pangye_update_component",status="done", args=dict(title=GONE)),GONE])
        reply = submit("now",**sources)
        self.assertEqual(reply["content"],"clear")
        self.assertEqual((root/"data/output").read_text(),"clear")
        call = list(k.events.responses("test"))[-1]
        data = k.body.blob_get(call["files"][OBSERVATION],"test")
        self.assertNotIn(GONE,data.decode())
        visible = json.loads(data)["sources"]
        self.assertEqual(visible["component"][1]["checkedOrdinals"],[1])
        self.assertEqual(visible["component"][2]["metrics"],{"value":12})
        self.assertEqual(visible["interactions"][2]["id"],"paper")
        self.assertEqual(visible["tools"][0],dict(tool="pangye_update_component",status="done"))
        self.assertFalse(replay_all(k)["failed"])

    def test_explicit_marker_keeps_only_that_work_and_only_the_requested_revision(self):
        item = dict(kind="quoted_work",id="sample",work_id="sample",title=KEPT,author_id="local",
                    work_version="r1",manifest_sha256="b"*64,question="why",left_to_right=["one","two"])
        msg = "【作品引用 sample "+"b"*64+"】\n【用户提问】这是什么？"
        rec = dict(user=msg, desk=[],sources=dict(component=[dict(item,manifest_sha256="c"*64,title=GONE),
                                                    dict(item,listener=GONE,detail=GONE)]))
        after_change(rec,())
        self.assertEqual(rec["sources"]["component"][1],item)
        self.assertNotIn(GONE,str(rec))
        for user in ("again", "【用户提问】"+msg.split("【用户提问】")[0], "【作品引用 sample "+"b"*64+"】"):
            rec = dict(user=user,desk=[],sources=dict(component=[item]))
            after_change(rec,())
            self.assertNotIn(KEPT,str(rec))

    def test_current_numeric_signals_and_normal_tool_spec_survive(self):
        checked = dict(name="interactions",kind="checklist",type="check",at=23,sessionId="foo",blockId="bar",index=0)
        glance = dict(name="component",kind="stage",type="summary",id="env",hash="v4",time=1.2,
                      at=22,taps=1,seeks=0,hits=0,lit=1,total=2)
        spec = dict(tool="pangye_layout_desk",status="spec",spec=dict(required=["reason"],fields="reason,columns",columns="0–6"))
        rows = dict(interactions=[checked],component=[glance],tools=[spec])
        rec = dict(user="now",desk=[],sources=json.loads(json.dumps(rows)))
        after_change(rec,())
        self.assertEqual(rec["sources"],rows)
